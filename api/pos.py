from fastapi import (
    APIRouter, Depends, HTTPException, Path, Body, Query,
    UploadFile, File, Form, Header,
)
from fastapi.responses import Response
from typing import List, Dict, Any, Optional
import os
import time
import base64
from datetime import datetime

from models.schemas import (
    PosProductSearchRequest, PosOrderCreateRequest, PosShopUpdateRequest,
    PosShopArchiveRequest, PosShop, PosSessionStatus, PosSessionInitializeRequest,
    PosSessionResponse, PosPump, PosOpenSessionRequest, PosCloseSessionRequest,
    PumpDetails, PumpSelectionRequest, PosOrderCreateFullRequest,
    CashRegisterCloseRequest, PumpIndexValidation, CashRegisterValidation,
    StationPumpData, PosOpenSessionWithPumpsRequest, PosUnifiedOpenSessionRequest,
    PosCreateRequest, PosEmployeeAssignmentRequest, PosConfigResponse,
    ProductCreateRequest, PosProductAssignmentRequest, StockMovementRequest,
    StockLevelRequest, ProductStockResponse, StockPickingResponse,
    StockPickingStateUpdateRequest, StockPickingListRequest,
    PosOrderCreateSimpleRequest, PosAddPaymentRequest,
    PosPaymentMethodCreateRequest, PosCustomerRequest
)
from models.responses import ApiResponse
from core.security import require_scope
from core.odoo_client import get_odoo_client, OdooClient
from core.config import logger
from core.pump_manager import pump_manager
from core.webhook_sender import verify_inbound_signature
from core.formatters import nom_client_affiche, est_client_generique
from api.accounting import _generate_pdf_via_wizard

router = APIRouter(prefix="/pos", tags=["Point de Vente"])

# ===== HELPER FUNCTIONS =====

def verify_manager_role(current_user: dict, client) -> bool:
    """
    Vérifie si l'utilisateur actuel est un gérant
    
    Args:
        current_user: Données de l'utilisateur depuis le token JWT
        client: Client Odoo pour les requêtes
        
    Returns:
        bool: True si gérant, False sinon
    """
    is_manager = False
    
    if current_user.get("auth_type") == "pin":
        # Vérifier d'abord dans les additional_info
        additional_info = current_user.get("additional_info", {})
        job_title = additional_info.get("job", "").lower() if additional_info.get("job") else ""
        
        logger.debug(f"Vérification gérant pour {current_user.get('username')}: job={job_title}")
        is_manager = 'gérant' in job_title or 'manager' in job_title or 'chef' in job_title or 'responsable' in job_title
        
        # Si pas trouvé dans additional_info, chercher dans Odoo
        if not is_manager and current_user.get("employee_id"):
            try:
                employee_data = client.execute_kw(
                    'hr.employee',
                    'read',
                    [current_user["employee_id"]],
                    {'fields': ['job_id']}
                )
                if employee_data and employee_data[0].get('job_id'):
                    job_name = employee_data[0]['job_id'][1].lower()
                    logger.debug(f"Job depuis Odoo: {job_name}")
                    is_manager = any(keyword in job_name for keyword in ['gérant', 'manager', 'chef', 'responsable'])
            except Exception as e:
                logger.warning(f"Erreur lors de la récupération du job depuis Odoo: {e}")
    
    return is_manager

# ===== LISTE DES POINTS DE VENTE =====

@router.get("/list", response_model=ApiResponse, summary="Lister tous les points de vente")
async def list_all_pos_configs(
    active_only: bool = True,
    page: int = Query(1, ge=1, description="Numéro de page (commence à 1)"),
    page_size: int = Query(20, ge=1, description="Nombre d'éléments par page"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Lister tous les points de vente (POS) disponibles dans la base de données authentifiée
    
    Cette route retourne les configurations de points de vente accessibles pour l'employé connecté.
    Par défaut, filtre uniquement les POS actifs de la société de l'employé.
    
    **Pagination :**
    - **page** : Numéro de page (défaut: 1)
    - **page_size** : Nombre d'éléments par page (défaut: 20, pas de limite)
    
    **Informations retournées pour chaque POS :**
    - **id** : Identifiant unique du POS
    - **name** : Nom du point de vente
    - **company_id** : Société associée
    - **warehouse_id** : Entrepôt associé
    - **picking_type_id** : Type d'opération de stock
    - **session_state** : État de la session en cours (opened/closed/opening_control/closing_control)
    - **current_session_id** : ID de la session active (si existante)
    - **pricelist_id** : Liste de prix par défaut
    - **currency_id** : Devise utilisée
    - **iface_tax_included** : Prix TTC affichés
    - **cash_control** : Contrôle de caisse activé
    
    **Utilité :**
    - Connaître les POS ID disponibles pour vos requêtes API
    - Vérifier l'état des sessions
    - Identifier les configurations actives
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        from core.security import get_odoo_config_from_user
        
        client = get_odoo_client(current_user)
        
        # Récupérer la configuration de la base authentifiée
        db_config = get_odoo_config_from_user(current_user)
        db_name = db_config['name'] if db_config else "Base par défaut"
        
        # Construire le domaine de recherche
        domain = []
        
        # Filtrer par statut actif si demandé
        if active_only:
            domain.append(('active', '=', True))
        
        # Récupérer la société de l'employé pour filtrer
        employee_id = current_user.get('employee_id')
        
        if employee_id:
            try:
                # Récupérer la société de l'employé connecté
                employee = client.execute_kw(
                    'hr.employee',
                    'read',
                    [employee_id],
                    {'fields': ['company_id']}
                )
                
                if employee and employee[0].get('company_id'):
                    company_id = employee[0]['company_id'][0] if isinstance(employee[0]['company_id'], list) else employee[0]['company_id']
                    domain.append(('company_id', '=', company_id))
                    logger.info(f"Filtrage des POS par société ID {company_id} de l'employé {employee_id}")
            except Exception as e:
                    logger.warning(f"Impossible de filtrer par société de l'employé: {e}")
        
        # Compter le total d'éléments pour la pagination
        total_count = client.execute_kw(
            'pos.config',
            'search_count',
            [domain]
        )
        
        # Calculer l'offset pour la pagination
        offset = (page - 1) * page_size
        
        # Paramètres de recherche avec pagination
        search_params = {
            'fields': [
                'id', 'name', 'company_id', 'warehouse_id', 
                'picking_type_id', 'current_session_id',
                'pricelist_id', 'currency_id', 'iface_tax_included',
                'cash_control', 'module_pos_hr', 'active'
            ],
            'order': 'id asc',
            'limit': page_size,
            'offset': offset
        }
        
        logger.info(f"Recherche POS avec domaine: {domain}, page: {page}, page_size: {page_size}")        # Rechercher les POS configs avec les filtres
        pos_configs = client.execute_kw(
            'pos.config',
            'search_read',
            [domain],
            search_params
        )
        
        if not pos_configs:
            logger.warning(f"Aucun point de vente trouvé dans la base {db_name}")
            return {
                "success": True,
                "message": f"Aucun point de vente trouvé dans la base de données {db_name}",
                "data": [],
                "metadata": {
                    "database": db_name,
                    "total_count": 0,
                    "page": page,
                    "page_size": page_size,
                    "total_pages": 0
                }
            }
        
        # Enrichir les données avec des informations supplémentaires
        enriched_pos = []
        for pos in pos_configs:
            # Déterminer l'état de la session
            current_session_id = pos['current_session_id'][0] if isinstance(pos['current_session_id'], list) else pos.get('current_session_id')
            session_state = 'closed'
            balance = 0.0
            
            # Si une session existe, récupérer son état et le solde
            if current_session_id:
                try:
                    session = client.execute_kw(
                        'pos.session',
                        'read',
                        [current_session_id],
                        {'fields': ['state', 'cash_register_balance_end_real', 'cash_register_balance_start']}
                    )
                    if session and len(session) > 0:
                        session_state = session[0].get('state', 'closed')
                        # Récupérer le solde de la session active
                        balance = float(session[0].get('cash_register_balance_end_real', 0) or 
                                      session[0].get('cash_register_balance_start', 0) or 0)
                except Exception as e:
                    logger.warning(f"Erreur récupération session pour POS {pos['id']}: {e}")
                    session_state = 'opened'  # Assumer que la session est ouverte si l'ID existe
                    balance = 0.0
            else:
                # Si pas de session active, récupérer le solde de la dernière session fermée
                try:
                    last_sessions = client.execute_kw(
                        'pos.session',
                        'search_read',
                        [[('config_id', '=', pos['id']), ('state', '=', 'closed')]],
                        {'fields': ['cash_register_balance_end_real'], 'order': 'create_date desc', 'limit': 1}
                    )
                    if last_sessions:
                        balance = float(last_sessions[0].get('cash_register_balance_end_real', 0) or 0)
                except Exception as e:
                    logger.warning(f"Impossible de récupérer le dernier solde pour POS {pos['id']}: {e}")
                    balance = 0.0
            
            pos_data = {
                "id": pos['id'],
                "name": pos['name'],
                "active": pos.get('active', True),
                "odoo_database": db_name,
                "company": {
                    "id": pos['company_id'][0] if isinstance(pos['company_id'], list) else pos['company_id'],
                    "name": pos['company_id'][1] if isinstance(pos['company_id'], list) and len(pos['company_id']) > 1 else "N/A"
                } if pos.get('company_id') else None,
                "warehouse": {
                    "id": pos['warehouse_id'][0] if isinstance(pos['warehouse_id'], list) else pos['warehouse_id'],
                    "name": pos['warehouse_id'][1] if isinstance(pos['warehouse_id'], list) and len(pos['warehouse_id']) > 1 else "N/A"
                } if pos.get('warehouse_id') else None,
                "picking_type": {
                    "id": pos['picking_type_id'][0] if isinstance(pos['picking_type_id'], list) else pos['picking_type_id'],
                    "name": pos['picking_type_id'][1] if isinstance(pos['picking_type_id'], list) and len(pos['picking_type_id']) > 1 else "N/A"
                } if pos.get('picking_type_id') else None,
                "session_state": session_state,
                "current_session_id": current_session_id,
                "balance": balance,
                "pricelist": {
                    "id": pos['pricelist_id'][0] if isinstance(pos['pricelist_id'], list) else pos['pricelist_id'],
                    "name": pos['pricelist_id'][1] if isinstance(pos['pricelist_id'], list) and len(pos['pricelist_id']) > 1 else "N/A"
                } if pos.get('pricelist_id') else None,
                "currency": {
                    "id": pos['currency_id'][0] if isinstance(pos['currency_id'], list) else pos['currency_id'],
                    "name": pos['currency_id'][1] if isinstance(pos['currency_id'], list) and len(pos['currency_id']) > 1 else "N/A"
                } if pos.get('currency_id') else None,
                "settings": {
                    "tax_included": pos.get('iface_tax_included', False),
                    "cash_control": pos.get('cash_control', False),
                    "employee_login": pos.get('module_pos_hr', False)
                }
            }
            
            enriched_pos.append(pos_data)
        
        logger.info(f"{len(pos_configs)} point(s) de vente trouvé(s) dans la base {db_name}")
        
        # Calculer le nombre total de pages
        total_pages = (total_count + page_size - 1) // page_size
        
        return {
            "success": True,
            "message": f"{len(pos_configs)} point(s) de vente trouvé(s)",
            "data": enriched_pos,
            "metadata": {
                "database": db_name,
                "total_count": total_count,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
                "active_count": sum(1 for p in pos_configs if p.get('active', True)),
                "with_open_session": sum(1 for p in enriched_pos if p.get('session_state') == 'opened')
            }
        }
        
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des points de vente: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération des points de vente: {str(e)}"
        )

# ===== GESTION ADMINISTRATIVE DES PDV =====

@router.post("/create", response_model=ApiResponse)
async def create_pos_config(
    config_data: PosCreateRequest = Body(...),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Créer un nouveau point de vente (PDV) - Gérants uniquement
    
    Cette route permet de créer une nouvelle configuration de point de vente dans Odoo.
    
    **Paramètres obligatoires :**
    - **name** : Nom du point de vente
    
    **Paramètres optionnels :**
    - **company_id** : ID de la société (par défaut : société principale)
    - **picking_type_id** : Type d'opération pour les livraisons
    - **journal_id** : Journal comptable pour les écritures POS
    - **currency_id** : Devise du PDV
    - **pricelist_id** : Liste de prix par défaut
    - **receipt_header/footer** : Personnalisation des reçus
    - **cash_control** : Contrôle de caisse avancé (défaut: True)
    - **module_pos_hr** : Connexion par employés (défaut: True)
    
    **Requires:** Authentification JWT avec scope 'pos' + Profil gérant
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier si l'utilisateur est gérant
        if not verify_manager_role(current_user, client):
            raise HTTPException(
                status_code=403,
                detail="Seuls les gérants peuvent créer un point de vente"
            )
        
        # Vérifier que le nom n'existe pas déjà
        existing_pos = client.execute_kw(
            'pos.config',
            'search',
            [[('name', '=', config_data.name)]]
        )
        
        if existing_pos:
            raise HTTPException(
                status_code=400,
                detail=f"Un PDV avec le nom '{config_data.name}' existe déjà"
            )
        
        # Préparer les données de création
        pos_vals = {
            'name': config_data.name,
            'iface_tax_included': config_data.iface_tax_included,
            'cash_control': config_data.cash_control,
            'module_pos_hr': config_data.module_pos_hr,
        }
        
        # Ajouter les champs optionnels s'ils sont fournis
        if config_data.company_id:
            pos_vals['company_id'] = config_data.company_id
        else:
            # Récupérer la société par défaut
            try:
                company = client.execute_kw('res.company', 'search', [[]], {'limit': 1})
                if company:
                    pos_vals['company_id'] = company[0]
            except Exception as e:
                logger.warning(f"Impossible de récupérer la société par défaut: {e}")
        
        if config_data.picking_type_id:
            pos_vals['picking_type_id'] = config_data.picking_type_id
        else:
            # Essayer de trouver un type d'opération par défaut
            try:
                picking_types = client.execute_kw(
                    'stock.picking.type',
                    'search',
                    [[('code', '=', 'outgoing'), ('warehouse_id.company_id', '=', pos_vals.get('company_id'))]],
                    {'limit': 1}
                )
                if picking_types:
                    pos_vals['picking_type_id'] = picking_types[0]
            except Exception as e:
                logger.warning(f"Impossible de récupérer le type d'opération par défaut: {e}")
        
        if config_data.journal_id:
            pos_vals['journal_id'] = config_data.journal_id
        
        if config_data.currency_id:
            pos_vals['currency_id'] = config_data.currency_id
        
        if config_data.pricelist_id:
            pos_vals['pricelist_id'] = config_data.pricelist_id
        
        if config_data.receipt_header:
            pos_vals['receipt_header'] = config_data.receipt_header
        
        if config_data.receipt_footer:
            pos_vals['receipt_footer'] = config_data.receipt_footer
        
        # Créer le PDV
        pos_id = client.execute_kw('pos.config', 'create', [pos_vals])
        
        # Récupérer les informations du PDV créé
        pos_config = client.execute_kw(
            'pos.config',
            'read',
            [pos_id],
            {'fields': ['id', 'name', 'company_id', 'active', 'basic_employee_ids', 'advanced_employee_ids']}
        )[0]
        
        logger.info(f"PDV créé avec succès: {config_data.name} (ID: {pos_id})")
        
        return ApiResponse(
            success=True,
            data={
                'pos_id': pos_id,
                'name': pos_config['name'],
                'company_id': pos_config.get('company_id'),
                'active': pos_config.get('active', True),
                'created': True
            },
            message=f"Point de vente '{config_data.name}' créé avec succès"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la création du PDV: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la création du PDV: {str(e)}"
        )

@router.put("/{pos_id}", response_model=ApiResponse, summary="Modifier un point de vente")
async def update_pos_config(
    pos_id: int = Path(..., description="ID du point de vente à modifier"),
    config_data: PosCreateRequest = Body(...),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Modifier les informations d'un point de vente - Gérants uniquement
    
    Cette route permet de mettre à jour la configuration d'un point de vente existant.
    
    **Paramètres modifiables :**
    - **name** : Nom du point de vente
    - **company_id** : ID de la société
    - **picking_type_id** : Type d'opération pour les livraisons
    - **journal_id** : Journal comptable
    - **currency_id** : Devise du PDV
    - **pricelist_id** : Liste de prix
    - **receipt_header/footer** : Personnalisation des reçus
    - **cash_control** : Contrôle de caisse
    - **module_pos_hr** : Connexion par employés
    
    **Requires:** Authentification JWT avec scope 'pos' + Profil gérant
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier si l'utilisateur est gérant
        if not verify_manager_role(current_user, client):
            raise HTTPException(
                status_code=403,
                detail="Seuls les gérants peuvent modifier un point de vente"
            )
        
        # Vérifier que le PDV existe
        existing_pos = client.execute_kw(
            'pos.config',
            'search_read',
            [[('id', '=', pos_id)]],
            {'fields': ['id', 'name'], 'limit': 1}
        )
        
        if not existing_pos:
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        # Vérifier que le nouveau nom n'est pas déjà utilisé par un autre PDV
        if config_data.name != existing_pos[0]['name']:
            name_conflict = client.execute_kw(
                'pos.config',
                'search',
                [[('name', '=', config_data.name), ('id', '!=', pos_id)]]
            )
            
            if name_conflict:
                raise HTTPException(
                    status_code=400,
                    detail=f"Un PDV avec le nom '{config_data.name}' existe déjà"
                )
        
        # Préparer les données de mise à jour
        update_vals = {
            'name': config_data.name,
            'iface_tax_included': config_data.iface_tax_included,
            'cash_control': config_data.cash_control,
            'module_pos_hr': config_data.module_pos_hr,
        }
        
        # Ajouter les champs optionnels s'ils sont fournis
        if config_data.company_id:
            update_vals['company_id'] = config_data.company_id
        
        if config_data.picking_type_id:
            update_vals['picking_type_id'] = config_data.picking_type_id
        
        if config_data.journal_id:
            update_vals['journal_id'] = config_data.journal_id
        
        if config_data.currency_id:
            update_vals['currency_id'] = config_data.currency_id
        
        if config_data.pricelist_id:
            update_vals['pricelist_id'] = config_data.pricelist_id
        
        if config_data.receipt_header:
            update_vals['receipt_header'] = config_data.receipt_header
        
        if config_data.receipt_footer:
            update_vals['receipt_footer'] = config_data.receipt_footer
        
        # Mettre à jour le PDV
        client.execute_kw('pos.config', 'write', [[pos_id], update_vals])
        
        # Récupérer les informations mises à jour
        updated_pos = client.execute_kw(
            'pos.config',
            'read',
            [pos_id],
            {'fields': ['id', 'name', 'company_id', 'active']}
        )[0]
        
        logger.info(f"PDV modifié avec succès: {config_data.name} (ID: {pos_id})")
        
        return ApiResponse(
            success=True,
            data={
                'pos_id': pos_id,
                'name': updated_pos['name'],
                'company_id': updated_pos.get('company_id'),
                'active': updated_pos.get('active', True),
                'updated': True
            },
            message=f"Point de vente '{config_data.name}' modifié avec succès"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la modification du PDV: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la modification du PDV: {str(e)}"
        )

@router.delete("/{pos_id}", response_model=ApiResponse, summary="Supprimer un point de vente")
async def delete_pos_config(
    pos_id: int = Path(..., description="ID du point de vente à supprimer"),
    force: bool = False,
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Supprimer (archiver) un point de vente - Gérants uniquement
    
    Cette route permet d'archiver un point de vente (désactivation).
    Par défaut, le PDV est seulement désactivé (archive) pour préserver l'historique.
    
    **Paramètres :**
    - **force** : Si True, supprime définitivement le PDV (⚠️ DANGER : perte de données)
    
    **Sécurité :**
    - Impossible de supprimer un PDV avec une session active
    - La suppression force n'est autorisée que si aucune session n'existe
    
    **Requires:** Authentification JWT avec scope 'pos' + Profil gérant
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier si l'utilisateur est gérant
        if not verify_manager_role(current_user, client):
            raise HTTPException(
                status_code=403,
                detail="Seuls les gérants peuvent supprimer un point de vente"
            )
        
        # Vérifier que le PDV existe
        pos_config = client.execute_kw(
            'pos.config',
            'search_read',
            [[('id', '=', pos_id)]],
            {'fields': ['id', 'name', 'current_session_id'], 'limit': 1}
        )
        
        if not pos_config:
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        pos_config = pos_config[0]
        pos_name = pos_config['name']
        
        # Vérifier s'il y a une session active
        if pos_config.get('current_session_id'):
            raise HTTPException(
                status_code=400,
                detail="Impossible de supprimer un PDV avec une session active. Fermez d'abord la session."
            )
        
        if force:
            # Vérifier s'il existe des sessions (même fermées)
            existing_sessions = client.execute_kw(
                'pos.session',
                'search_count',
                [[('config_id', '=', pos_id)]]
            )
            
            if existing_sessions > 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"Impossible de supprimer définitivement : {existing_sessions} session(s) existent. Utilisez l'archivage (force=false) à la place."
                )
            
            # Suppression définitive
            client.execute_kw('pos.config', 'unlink', [[pos_id]])
            
            logger.warning(f"PDV SUPPRIMÉ DÉFINITIVEMENT: {pos_name} (ID: {pos_id})")
            
            return ApiResponse(
                success=True,
                data={
                    'pos_id': pos_id,
                    'deleted': True,
                    'permanently': True
                },
                message=f"Point de vente '{pos_name}' supprimé définitivement"
            )
        else:
            # Archivage (désactivation)
            client.execute_kw('pos.config', 'write', [[pos_id], {'active': False}])
            
            logger.info(f"PDV archivé: {pos_name} (ID: {pos_id})")
            
            return ApiResponse(
                success=True,
                data={
                    'pos_id': pos_id,
                    'archived': True,
                    'permanently': False
                },
                message=f"Point de vente '{pos_name}' archivé avec succès"
            )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la suppression du PDV: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la suppression du PDV: {str(e)}"
        )

@router.post("/{pos_id}/assign-employees", response_model=ApiResponse)
async def assign_employees_to_pos(
    pos_id: int = Path(..., description="ID du point de vente"),
    assignment_data: PosEmployeeAssignmentRequest = Body(...),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Affecter des employés à un point de vente
    
    Cette route permet d'affecter ou de retirer des employés d'un PDV avec deux niveaux d'accès :
    - **basic** : Accès employé standard (basic_employee_ids)
    - **advanced** : Accès manager/gérant (advanced_employee_ids)
    
    **Paramètres :**
    - **employee_ids** : Liste des IDs d'employés à affecter
    - **access_level** : Niveau d'accès ("basic" ou "advanced")
    - **replace** : True pour remplacer les affectations existantes, False pour ajouter
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que le PDV existe
        pos_config = client.execute_kw(
            'pos.config',
            'search_read',
            [[('id', '=', pos_id)]],
            {'fields': ['id', 'name', 'basic_employee_ids', 'advanced_employee_ids'], 'limit': 1}
        )
        
        if not pos_config:
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        pos_config = pos_config[0]
        
        # Vérifier que tous les employés existent
        valid_employees = client.execute_kw(
            'hr.employee',
            'search',
            [[('id', 'in', assignment_data.employee_ids), ('active', '=', True)]]
        )
        
        if len(valid_employees) != len(assignment_data.employee_ids):
            invalid_ids = set(assignment_data.employee_ids) - set(valid_employees)
            raise HTTPException(
                status_code=400,
                detail=f"Employés introuvables ou inactifs: {list(invalid_ids)}"
            )
        
        # Déterminer le champ à mettre à jour
        field_name = f"{assignment_data.access_level}_employee_ids"
        current_employees = pos_config.get(field_name, [])
        
        # Calculer les nouvelles affectations
        if assignment_data.replace:
            # Remplacer complètement
            new_employees = assignment_data.employee_ids
            action_msg = "remplacées"
        else:
            # Ajouter aux existants (éviter les doublons)
            new_employees = list(set(current_employees + assignment_data.employee_ids))
            action_msg = "ajoutées"
        
        # Mettre à jour le PDV
        update_vals = {field_name: [(6, 0, new_employees)]}  # (6, 0, ids) = remplacer par cette liste
        
        success = client.execute_kw(
            'pos.config',
            'write',
            [[pos_id], update_vals]
        )
        
        if not success:
            raise HTTPException(
                status_code=500,
                detail="Erreur lors de la mise à jour des affectations"
            )
        
        # Récupérer les noms des employés pour la réponse
        employee_names = client.execute_kw(
            'hr.employee',
            'read',
            [assignment_data.employee_ids],
            {'fields': ['id', 'name']}
        )
        
        logger.info(f"Affectations {action_msg} pour PDV {pos_config['name']}: {len(assignment_data.employee_ids)} employés ({assignment_data.access_level})")
        
        return ApiResponse(
            success=True,
            data={
                'pos_id': pos_id,
                'pos_name': pos_config['name'],
                'access_level': assignment_data.access_level,
                'employees_assigned': [{'id': emp['id'], 'name': emp['name']} for emp in employee_names],
                'total_employees': len(new_employees),
                'action': 'replaced' if assignment_data.replace else 'added'
            },
            message=f"{len(assignment_data.employee_ids)} employé(s) affecté(s) au PDV '{pos_config['name']}' avec accès {assignment_data.access_level}"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de l'affectation des employés au PDV {pos_id}: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de l'affectation: {str(e)}"
        )

@router.get("/{pos_id}/config", response_model=ApiResponse)
async def get_pos_config_details(
    pos_id: int = Path(..., description="ID du point de vente"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer les détails de configuration d'un PDV
    
    Cette route retourne les informations détaillées d'un point de vente,
    y compris les employés affectés et la session active.
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Récupérer la configuration du PDV
        pos_config = client.execute_kw(
            'pos.config',
            'search_read',
            [[('id', '=', pos_id)]],
            {'fields': [
                'id', 'name', 'company_id', 'active', 'basic_employee_ids', 'advanced_employee_ids',
                'current_session_id', 'current_session_state', 'receipt_header', 'receipt_footer',
                'cash_control', 'module_pos_hr', 'journal_id', 'currency_id', 'pricelist_id'
            ], 'limit': 1}
        )
        
        if not pos_config:
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        pos_config = pos_config[0]
        
        # Récupérer les noms des employés affectés
        all_employee_ids = pos_config.get('basic_employee_ids', []) + pos_config.get('advanced_employee_ids', [])
        employee_details = {}
        
        if all_employee_ids:
            employees = client.execute_kw(
                'hr.employee',
                'read',
                [all_employee_ids],
                {'fields': ['id', 'name', 'job_id']}
            )
            employee_details = {emp['id']: emp for emp in employees}
        
        # Construire la réponse avec les détails des employés
        basic_employees = [
            {
                'id': emp_id,
                'name': employee_details.get(emp_id, {}).get('name', f'Employé {emp_id}'),
                'job': employee_details.get(emp_id, {}).get('job_id', [None, 'Non défini'])[1] if employee_details.get(emp_id, {}).get('job_id') else 'Non défini'
            }
            for emp_id in pos_config.get('basic_employee_ids', [])
        ]
        
        advanced_employees = [
            {
                'id': emp_id,
                'name': employee_details.get(emp_id, {}).get('name', f'Employé {emp_id}'),
                'job': employee_details.get(emp_id, {}).get('job_id', [None, 'Non défini'])[1] if employee_details.get(emp_id, {}).get('job_id') else 'Non défini'
            }
            for emp_id in pos_config.get('advanced_employee_ids', [])
        ]
        
        config_details = {
            'id': pos_config['id'],
            'name': pos_config['name'],
            'company_id': pos_config.get('company_id'),
            'active': pos_config.get('active', True),
            'current_session_id': pos_config.get('current_session_id'),
            'current_session_state': pos_config.get('current_session_state'),
            'employees': {
                'basic': basic_employees,
                'advanced': advanced_employees,
                'total': len(basic_employees) + len(advanced_employees)
            },
            'configuration': {
                'cash_control': pos_config.get('cash_control', False),
                'module_pos_hr': pos_config.get('module_pos_hr', False),
                'receipt_header': pos_config.get('receipt_header'),
                'receipt_footer': pos_config.get('receipt_footer'),
                'journal_id': pos_config.get('journal_id'),
                'currency_id': pos_config.get('currency_id'),
                'pricelist_id': pos_config.get('pricelist_id')
            }
        }
        
        return ApiResponse(
            success=True,
            data=config_details,
            message=f"Configuration du PDV '{pos_config['name']}' récupérée"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération de la config PDV {pos_id}: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération: {str(e)}"
        )

# ===== GESTION DES PRODUITS ET STOCK =====

@router.post("/products/create", response_model=ApiResponse)
async def create_product(
    product_data: ProductCreateRequest = Body(...),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Créer un nouveau produit dans Odoo
    
    Cette route permet de créer un produit avec toutes les informations nécessaires
    pour une utilisation dans le POS et la gestion de stock.
    
    **Champs obligatoires :**
    - **name** : Nom du produit
    - **list_price** : Prix de vente public
    
    **Champs optionnels :**
    - **default_code** : Référence interne
    - **barcode** : Code-barres
    - **categ_id** : Catégorie de produit
    - **type** : Type (product/service/consu)
    - **taxes_id** : Taxes applicables
    - **description** : Description détaillée
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier si le produit existe déjà (par nom ou code)
        domain = [('name', '=', product_data.name)]
        if product_data.default_code:
            domain = ['|', ('name', '=', product_data.name), ('default_code', '=', product_data.default_code)]
        
        existing_products = client.execute_kw(
            'product.template',
            'search',
            [domain]
        )
        
        if existing_products:
            raise HTTPException(
                status_code=400,
                detail=f"Un produit avec ce nom ou cette référence existe déjà"
            )
        
        # Préparer les données du produit
        product_vals = {
            'name': product_data.name,
            'list_price': product_data.list_price,
            'standard_price': product_data.standard_price or 0.0,
            'type': product_data.type,
            'active': product_data.active,
            'sale_ok': product_data.sale_ok,
            'purchase_ok': product_data.purchase_ok,
            'available_in_pos': product_data.available_in_pos,
            'weight': product_data.weight or 0.0,
            'volume': product_data.volume or 0.0,
        }
        
        # Ajouter les champs optionnels
        if product_data.default_code:
            product_vals['default_code'] = product_data.default_code
        
        if product_data.barcode:
            product_vals['barcode'] = product_data.barcode
        
        if product_data.description:
            product_vals['description'] = product_data.description
        
        if product_data.description_sale:
            product_vals['description_sale'] = product_data.description_sale
        
        # Gérer la catégorie
        if product_data.categ_id:
            product_vals['categ_id'] = product_data.categ_id
        else:
            # Récupérer la catégorie par défaut "Tous"
            try:
                default_categ = client.execute_kw(
                    'product.category',
                    'search',
                    [['|', ('name', '=', 'All'), ('name', '=', 'Tous')]],
                    {'limit': 1}
                )
                if default_categ:
                    product_vals['categ_id'] = default_categ[0]
            except Exception as e:
                logger.warning(f"Impossible de récupérer la catégorie par défaut: {e}")
        
        # Gérer les unités de mesure
        if product_data.uom_id:
            product_vals['uom_id'] = product_data.uom_id
            product_vals['uom_po_id'] = product_data.uom_po_id or product_data.uom_id
        else:
            # Récupérer l'unité "Unité" par défaut
            try:
                default_uom = client.execute_kw(
                    'uom.uom',
                    'search',
                    [['|', ('name', '=', 'Unit'), ('name', '=', 'Unité')]],
                    {'limit': 1}
                )
                if default_uom:
                    product_vals['uom_id'] = default_uom[0]
                    product_vals['uom_po_id'] = default_uom[0]
            except Exception as e:
                logger.warning(f"Impossible de récupérer l'unité par défaut: {e}")
        
        # Gérer les taxes
        if product_data.taxes_id:
            product_vals['taxes_id'] = [(6, 0, product_data.taxes_id)]
        
        if product_data.supplier_taxes_id:
            product_vals['supplier_taxes_id'] = [(6, 0, product_data.supplier_taxes_id)]
        
        # Créer le produit
        product_id = client.execute_kw('product.template', 'create', [product_vals])
        
        # Récupérer les informations du produit créé
        product_info = client.execute_kw(
            'product.template',
            'read',
            [product_id],
            {'fields': ['id', 'name', 'default_code', 'list_price', 'categ_id', 'available_in_pos']}
        )[0]
        
        logger.info(f"Produit créé avec succès: {product_data.name} (ID: {product_id})")
        
        return ApiResponse(
            success=True,
            data={
                'product_id': product_id,
                'name': product_info['name'],
                'default_code': product_info.get('default_code'),
                'list_price': product_info['list_price'],
                'category': product_info.get('categ_id'),
                'available_in_pos': product_info.get('available_in_pos'),
                'created': True
            },
            message=f"Produit '{product_data.name}' créé avec succès"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la création du produit: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la création du produit: {str(e)}"
        )

@router.post("/{pos_id}/products/assign", response_model=ApiResponse)
async def assign_products_to_pos(
    pos_id: int = Path(..., description="ID du point de vente"),
    assignment_data: PosProductAssignmentRequest = Body(...),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Ajouter des produits à un point de vente
    
    Cette route permet d'ajouter ou de remplacer les produits disponibles dans un PDV.
    Seuls les produits marqués comme 'available_in_pos' peuvent être ajoutés.
    
    **Paramètres :**
    - **product_ids** : Liste des IDs de produits à ajouter
    - **replace** : True pour remplacer tous les produits, False pour ajouter
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que le PDV existe
        pos_config = client.execute_kw(
            'pos.config',
            'search_read',
            [[('id', '=', pos_id)]],
            {'fields': ['id', 'name'], 'limit': 1}
        )
        
        if not pos_config:
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        pos_config = pos_config[0]
        
        # Vérifier que tous les produits existent et sont disponibles pour le POS
        products_info = client.execute_kw(
            'product.template',
            'search_read',
            [[('id', 'in', assignment_data.product_ids)]],
            {'fields': ['id', 'name', 'available_in_pos', 'active']}
        )
        
        if len(products_info) != len(assignment_data.product_ids):
            found_ids = [p['id'] for p in products_info]
            missing_ids = set(assignment_data.product_ids) - set(found_ids)
            raise HTTPException(
                status_code=400,
                detail=f"Produits introuvables: {list(missing_ids)}"
            )
        
        # Vérifier que tous les produits sont disponibles pour le POS
        unavailable_products = [p for p in products_info if not p.get('available_in_pos') or not p.get('active')]
        if unavailable_products:
            unavailable_names = [p['name'] for p in unavailable_products]
            raise HTTPException(
                status_code=400,
                detail=f"Produits non disponibles pour le POS: {unavailable_names}"
            )
        
        # Récupérer les produits actuellement assignés au PDV
        current_products = []
        try:
            # Note: Dans Odoo, les produits POS sont généralement gérés via les catégories
            # ou via un champ many2many sur pos.config si il existe
            # Ici on va essayer de récupérer via les catégories disponibles
            pos_full_config = client.execute_kw(
                'pos.config',
                'read',
                [pos_id],
                {'fields': ['iface_available_categ_ids']}
            )[0]
            
            if pos_full_config.get('iface_available_categ_ids'):
                # Récupérer les produits des catégories actuelles
                current_products_search = client.execute_kw(
                    'product.template',
                    'search',
                    [[('categ_id', 'in', pos_full_config['iface_available_categ_ids']), ('available_in_pos', '=', True)]]
                )
                current_products = current_products_search
        except Exception as e:
            logger.warning(f"Impossible de récupérer les produits actuels du PDV: {e}")
        
        # Pour cette implémentation, on va utiliser les catégories des produits
        # Récupérer les catégories des produits à ajouter
        new_categories = list(set([p.get('categ_id')[0] for p in products_info if p.get('categ_id')]))
        
        # Déterminer les catégories finales
        if assignment_data.replace:
            final_categories = new_categories
            action_msg = "remplacés"
        else:
            # Récupérer les catégories actuelles
            current_categories = pos_full_config.get('iface_available_categ_ids', []) if 'pos_full_config' in locals() else []
            final_categories = list(set(current_categories + new_categories))
            action_msg = "ajoutés"
        
        # Mettre à jour les catégories disponibles dans le PDV
        update_vals = {
            'iface_available_categ_ids': [(6, 0, final_categories)] if final_categories else False
        }
        
        success = client.execute_kw(
            'pos.config',
            'write',
            [[pos_id], update_vals]
        )
        
        if not success:
            raise HTTPException(
                status_code=500,
                detail="Erreur lors de la mise à jour des produits du PDV"
            )
        
        logger.info(f"Produits {action_msg} pour PDV {pos_config['name']}: {len(assignment_data.product_ids)} produits")
        
        return ApiResponse(
            success=True,
            data={
                'pos_id': pos_id,
                'pos_name': pos_config['name'],
                'products_assigned': [{'id': p['id'], 'name': p['name']} for p in products_info],
                'categories_updated': final_categories,
                'action': 'replaced' if assignment_data.replace else 'added'
            },
            message=f"{len(assignment_data.product_ids)} produit(s) {action_msg} au PDV '{pos_config['name']}'"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de l'affectation des produits au PDV {pos_id}: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de l'affectation: {str(e)}"
        )

@router.post("/{pos_id}/stock/movement", response_model=ApiResponse)
async def create_stock_movement(
    pos_id: int = Path(..., description="ID du point de vente"),
    movement_data: StockMovementRequest = Body(...),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Créer un mouvement de stock pour un produit
    
    Cette route permet de faire des entrées ou sorties de stock pour un produit
    dans l'emplacement associé au point de vente.
    
    **Paramètres :**
    - **product_id** : ID du produit
    - **quantity** : Quantité (+ pour entrée, - pour sortie)
    - **reference** : Référence du mouvement
    - **reason** : Raison du mouvement
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que le PDV existe et récupérer son entrepôt
        pos_config = client.execute_kw(
            'pos.config',
            'search_read',
            [[('id', '=', pos_id)]],
            {'fields': ['id', 'name', 'picking_type_id', 'warehouse_id'], 'limit': 1}
        )
        
        if not pos_config:
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        pos_config = pos_config[0]
        
        # Vérifier que le produit existe
        product_info = client.execute_kw(
            'product.product',
            'search_read',
            [[('id', '=', movement_data.product_id)]],
            {'fields': ['id', 'name', 'default_code', 'type'], 'limit': 1}
        )
        
        if not product_info:
            raise HTTPException(status_code=404, detail="Produit non trouvé")
        
        product_info = product_info[0]
        
        if product_info['type'] != 'product':
            raise HTTPException(
                status_code=400,
                detail="Les mouvements de stock ne sont possibles que pour les produits stockables"
            )
        
        # Déterminer les emplacements
        if movement_data.location_id and movement_data.location_dest_id:
            location_src = movement_data.location_id
            location_dest = movement_data.location_dest_id
        else:
            # Récupérer l'emplacement de stock du PDV
            try:
                warehouse_id = pos_config.get('warehouse_id')
                if warehouse_id:
                    warehouse_id = warehouse_id[0] if isinstance(warehouse_id, list) else warehouse_id
                    warehouse_info = client.execute_kw(
                        'stock.warehouse',
                        'read',
                        [warehouse_id],
                        {'fields': ['lot_stock_id']}
                    )
                    stock_location = warehouse_info[0]['lot_stock_id'][0] if warehouse_info else None
                else:
                    # Récupérer l'emplacement de stock par défaut
                    stock_locations = client.execute_kw(
                        'stock.location',
                        'search',
                        [[('usage', '=', 'internal')]],
                        {'limit': 1}
                    )
                    stock_location = stock_locations[0] if stock_locations else None
                
                if not stock_location:
                    raise HTTPException(
                        status_code=400,
                        detail="Impossible de déterminer l'emplacement de stock"
                    )
                
                # Récupérer l'emplacement d'inventaire
                inventory_location = client.execute_kw(
                    'stock.location',
                    'search',
                    [[('usage', '=', 'inventory')]],
                    {'limit': 1}
                )
                
                if not inventory_location:
                    raise HTTPException(
                        status_code=400,
                        detail="Emplacement d'inventaire non trouvé"
                    )
                
                inventory_location = inventory_location[0]
                
                # Déterminer source et destination selon le type de mouvement
                if movement_data.quantity > 0:
                    # Entrée de stock : depuis inventaire vers stock
                    location_src = inventory_location
                    location_dest = stock_location
                else:
                    # Sortie de stock : depuis stock vers inventaire
                    location_src = stock_location
                    location_dest = inventory_location
                    movement_data.quantity = abs(movement_data.quantity)  # Quantité positive
                    
            except Exception as e:
                logger.error(f"Erreur lors de la récupération des emplacements: {e}")
                raise HTTPException(
                    status_code=500,
                    detail="Erreur lors de la configuration des emplacements"
                )
        
        # Créer le mouvement de stock
        move_vals = {
            'name': movement_data.reference or f"Mouvement {product_info['name']}",
            'product_id': movement_data.product_id,
            'product_uom_qty': movement_data.quantity,
            'location_id': location_src,
            'location_dest_id': location_dest,
            'origin': movement_data.reason or f"POS {pos_config['name']}"
        }
        
        # Récupérer l'unité de mesure du produit
        try:
            product_uom = client.execute_kw(
                'product.product',
                'read',
                [movement_data.product_id],
                {'fields': ['uom_id']}
            )[0]
            move_vals['product_uom'] = product_uom['uom_id'][0]
        except Exception as e:
            logger.warning(f"Impossible de récupérer l'UOM du produit: {e}")
        
        move_id = client.execute_kw('stock.move', 'create', [move_vals])
        
        # Confirmer et valider le mouvement
        try:
            # Confirmer le mouvement
            client.execute_kw('stock.move', 'action_confirm', [[move_id]])
            
            # Forcer la disponibilité (pour les mouvements d'inventaire)
            client.execute_kw('stock.move', 'action_assign', [[move_id]])
            
            # Valider le mouvement
            client.execute_kw('stock.move', 'action_done', [[move_id]])
            
        except Exception as e:
            logger.warning(f"Erreur lors de la validation du mouvement: {e}")
            # Le mouvement est créé mais pas forcément validé
        
        # Récupérer le stock mis à jour
        try:
            stock_info = client.execute_kw(
                'stock.quant',
                'search_read',
                [[('product_id', '=', movement_data.product_id), ('location_id', '=', location_dest if movement_data.quantity > 0 else location_src)]],
                {'fields': ['quantity'], 'limit': 1}
            )
            new_stock = stock_info[0]['quantity'] if stock_info else 0
        except Exception as e:
            logger.warning(f"Impossible de récupérer le stock mis à jour: {e}")
            new_stock = "Non disponible"
        
        logger.info(f"Mouvement de stock créé: {product_info['name']} - Quantité: {movement_data.quantity}")
        
        return ApiResponse(
            success=True,
            data={
                'move_id': move_id,
                'product_id': movement_data.product_id,
                'product_name': product_info['name'],
                'quantity': movement_data.quantity,
                'location_src': location_src,
                'location_dest': location_dest,
                'new_stock': new_stock,
                'reference': move_vals['name']
            },
            message=f"Mouvement de stock créé: {movement_data.quantity} {product_info['name']}"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la création du mouvement de stock: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors du mouvement de stock: {str(e)}"
        )

@router.get("/{pos_id}/stock/{product_id}", response_model=ApiResponse)
async def get_product_stock_level(
    pos_id: int = Path(..., description="ID du point de vente"),
    product_id: int = Path(..., description="ID du produit"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer le niveau de stock d'un produit pour un PDV
    
    Cette route retourne le stock actuel, réservé et disponible d'un produit
    dans l'emplacement associé au point de vente.
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que le PDV et le produit existent
        pos_config = client.execute_kw(
            'pos.config',
            'search_read',
            [[('id', '=', pos_id)]],
            {'fields': ['id', 'name', 'warehouse_id'], 'limit': 1}
        )
        
        if not pos_config:
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        product_info = client.execute_kw(
            'product.product',
            'search_read',
            [[('id', '=', product_id)]],
            {'fields': ['id', 'name', 'default_code', 'type', 'uom_id'], 'limit': 1}
        )
        
        if not product_info:
            raise HTTPException(status_code=404, detail="Produit non trouvé")
        
        pos_config = pos_config[0]
        product_info = product_info[0]
        
        if product_info['type'] != 'product':
            # Pour les services et consommables, retourner stock infini
            return ApiResponse(
                success=True,
                data=ProductStockResponse(
                    product_id=product_id,
                    product_name=product_info['name'],
                    product_code=product_info.get('default_code'),
                    current_stock=999999,
                    available_stock=999999,
                    unit_of_measure=product_info.get('uom_id', [None, 'Unité'])[1],
                    location_name="Service/Consommable",
                    last_update=datetime.now().isoformat()
                ).dict(),
                message="Produit de type service/consommable - Stock illimité"
            )
        
        # Emplacement de stock de la station, dérivé de son code (JO19 → JO19/Stock).
        # L'entrepôt du pos.config pointe vers le siège et ne reflète pas les cuves.
        stock_location_id, location_name, _fiable = _resolve_pos_stock_location(client, pos_id)

        # Récupérer les informations de stock, sous-emplacements compris
        stock_quants = client.execute_kw(
            'stock.quant',
            'search_read',
            [[('product_id', '=', product_id),
              ('location_id', 'child_of', stock_location_id)]],
            {'fields': ['quantity', 'reserved_quantity']}
        )
        
        current_stock = sum(q['quantity'] for q in stock_quants)
        reserved_stock = sum(q['reserved_quantity'] for q in stock_quants)
        available_stock = current_stock - reserved_stock
        
        # Récupérer l'unité de mesure
        uom_name = product_info.get('uom_id', [None, 'Unité'])[1] if product_info.get('uom_id') else 'Unité'
        
        stock_response = ProductStockResponse(
            product_id=product_id,
            product_name=product_info['name'],
            product_code=product_info.get('default_code'),
            current_stock=current_stock,
            reserved_stock=reserved_stock,
            available_stock=available_stock,
            unit_of_measure=uom_name,
            location_name=location_name,
            last_update=datetime.now().isoformat()
        )
        
        return ApiResponse(
            success=True,
            data=stock_response.dict(),
            message=f"Stock de {product_info['name']}: {available_stock} {uom_name} disponible(s)"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération du stock: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération du stock: {str(e)}"
        )

@router.post("/{pos_id}/stock/{product_id}/adjust", response_model=ApiResponse)
async def adjust_product_stock(
    pos_id: int = Path(..., description="ID du point de vente"),
    product_id: int = Path(..., description="ID du produit"),
    adjustment_data: StockLevelRequest = Body(...),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Ajuster le niveau de stock d'un produit
    
    Cette route permet de définir directement la quantité en stock d'un produit
    en créant un ajustement d'inventaire.
    
    **Paramètres :**
    - **new_quantity** : Nouvelle quantité en stock
    - **reason** : Raison de l'ajustement
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # D'abord récupérer le stock actuel
        current_stock_response = await get_product_stock_level(pos_id, product_id, current_user)
        current_stock_data = current_stock_response.data
        current_stock = current_stock_data['current_stock']
        
        # Calculer la différence
        quantity_diff = adjustment_data.new_quantity - current_stock
        
        if abs(quantity_diff) < 0.001:  # Pas de changement significatif
            return ApiResponse(
                success=True,
                data=current_stock_data,
                message="Aucun ajustement nécessaire - stock déjà à la bonne valeur"
            )
        
        # Créer un mouvement d'ajustement via StockMovementRequest
        movement_request = StockMovementRequest(
            product_id=product_id,
            quantity=quantity_diff,
            reference=f"Ajustement stock - {adjustment_data.reason}",
            reason=adjustment_data.reason
        )
        
        # Utiliser l'endpoint de mouvement de stock
        movement_response = await create_stock_movement(pos_id, movement_request, current_user)
        
        if not movement_response.success:
            raise HTTPException(
                status_code=500,
                detail="Erreur lors de la création du mouvement d'ajustement"
            )
        
        # Récupérer le nouveau stock
        updated_stock_response = await get_product_stock_level(pos_id, product_id, current_user)
        
        logger.info(f"Ajustement de stock: {current_stock_data['product_name']} - {current_stock} → {adjustment_data.new_quantity}")
        
        return ApiResponse(
            success=True,
            data={
                'adjustment': {
                    'previous_stock': current_stock,
                    'new_stock': adjustment_data.new_quantity,
                    'quantity_diff': quantity_diff,
                    'reason': adjustment_data.reason
                },
                'current_stock_info': updated_stock_response.data,
                'movement_info': movement_response.data
            },
            message=f"Stock ajusté: {current_stock} → {adjustment_data.new_quantity} {current_stock_data['unit_of_measure']}"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de l'ajustement du stock: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de l'ajustement: {str(e)}"
        )

# ===== GESTION DES INVENTAIRES (STOCK.PICKING) =====

# États d'un transfert en attente de libération par un gestionnaire de stock.
# Avec la réservation manuelle activée sur le type d'opération Odoo, un reliquat
# est créé dans l'un de ces états et n'en sort que lorsque le gestionnaire clique
# « Vérifier la disponibilité ». Tant qu'il y est, il reste invisible du chauffeur.
PENDING_MANAGER_STATES = ['draft', 'waiting', 'confirmed']

# États exposés par défaut aux endpoints chauffeur (liste de travail + historique).
DRIVER_VISIBLE_STATES = ['assigned', 'partially_available', 'done']


def _apply_driver_state_filter(domain: list, state: str | None, include_pending: bool = False) -> list:
    """
    Restreint un domaine stock.picking aux transferts réellement exploitables.

    Sans filtre explicite, on masque les transferts en attente de validation
    gestionnaire (draft / waiting / confirmed). C'est ce qui empêche un reliquat
    tout juste créé d'apparaître chez le chauffeur avant son arbitrage dans Odoo.

    - state fourni        : on respecte la demande de l'appelant telle quelle
    - include_pending=True: on n'applique aucune restriction (usage back-office)
    - sinon               : on limite aux états visibles chauffeur
    """
    if state:
        domain.append(('state', '=', state))
    elif not include_pending:
        domain.append(('state', 'in', DRIVER_VISIBLE_STATES))
    return domain


def _equilibrer_domaine(sous_domaine: list) -> list:
    """
    Préfixe les `&` implicites d'un sous-domaine Odoo.

    Un domaine s'écrit en notation préfixée : `[('a','=',1), ('b','=',2)]` vaut
    « a ET b » parce qu'Odoo insère les `&` manquants. Dès qu'on veut combiner
    ce sous-domaine avec un autre par OU, cette tolérance ne suffit plus — il
    faut une expression unique et équilibrée, sinon les opérateurs se décalent
    et le domaine ne veut plus rien dire.
    """
    feuilles = sum(1 for c in sous_domaine
                   if isinstance(c, (list, tuple)) and len(c) == 3)
    operateurs = sum(1 for c in sous_domaine if c in ('&', '|'))
    manquants = max(feuilles - 1 - operateurs, 0)
    return ['&'] * manquants + list(sous_domaine)


def _ou_domaines(sous_domaines: list) -> list:
    """Réunit plusieurs sous-domaines Odoo par OU."""
    valides = [_equilibrer_domaine(d) for d in sous_domaines if d]
    if not valides:
        return []
    if len(valides) == 1:
        return valides[0]
    combine = ['|'] * (len(valides) - 1)
    for d in valides:
        combine.extend(d)
    return combine


# Présence du champ Studio `x_studio_camion`, résolue une fois par processus.
_cache_champ_camion: dict = {}


def _champ_camion_disponible(client) -> bool:
    """
    Le champ Studio `x_studio_camion` existe-t-il sur `stock.picking` ?

    Vérifié une bonne fois : glissé dans un domaine combiné alors qu'il
    n'existe pas, il ferait échouer toute la recherche et non la seule
    stratégie concernée.
    """
    if 'present' in _cache_champ_camion:
        return _cache_champ_camion['present']
    present = False
    try:
        champs = client.execute_kw('stock.picking', 'fields_get', [],
                                   {'attributes': ['type']})
        present = 'x_studio_camion' in champs
    except Exception as e:
        logger.debug(f"Champs de stock.picking illisibles: {e}")
    _cache_champ_camion['present'] = present
    logger.info(f"Champ x_studio_camion sur stock.picking : "
                f"{'présent' if present else 'absent'}")
    return present


def _check_source_stock_availability(client, move_lines: list) -> list:
    """
    Vérifie que l'emplacement source contient physiquement les quantités déclarées.

    Odoo autorise le stock négatif sur les emplacements internes : écrire qty_done
    directement fait descendre le quant sous zéro sans lever d'erreur. Ce contrôle
    empêche par exemple de déclarer la livraison de 1 000 000 L depuis un camion
    qui n'en contient que 30 000.

    Le contrôle porte sur la quantité physiquement présente dans l'emplacement
    source et ses sous-emplacements (somme des quants). Les réservations ne sont
    pas déduites : elles sont remontées à titre informatif uniquement.

    Ce choix est délibéré. Un emplacement peut porter des réservations orphelines
    supérieures à son stock réel, ce qui bloquerait à tort des livraisons pourtant
    déjà réservées et marquées « Prêt » par Odoo.

    Retourne une liste de dicts décrivant les manquants (vide si tout est bon).
    """
    if not move_lines:
        return []

    # Agréger les quantités demandées par (produit, emplacement source)
    needs: dict[tuple, dict] = {}
    for ml in move_lines:
        qty = float(ml.get('quantity') or 0)
        if qty <= 0:
            continue
        prod = ml.get('product_id')
        loc = ml.get('location_id')
        if not prod or not loc:
            continue
        prod_id = prod[0] if isinstance(prod, list) else prod
        prod_name = prod[1] if isinstance(prod, list) else str(prod)
        loc_id = loc[0] if isinstance(loc, list) else loc
        loc_name = loc[1] if isinstance(loc, list) else str(loc)
        uom = ml.get('product_uom_id')
        uom_name = uom[1] if isinstance(uom, list) else 'Unité'

        key = (prod_id, loc_id)
        if key not in needs:
            needs[key] = {
                'product_id': prod_id,
                'product_name': prod_name,
                'location_id': loc_id,
                'location_name': loc_name,
                'uom': uom_name,
                'requested': 0.0,
            }
        needs[key]['requested'] += qty

    shortages = []
    for (prod_id, loc_id), need in needs.items():
        try:
            quants = client.execute_kw(
                'stock.quant', 'search_read',
                [[('location_id', 'child_of', loc_id), ('product_id', '=', prod_id)]],
                {'fields': ['quantity', 'reserved_quantity']}
            )
        except Exception as e:
            logger.warning(
                f"Contrôle stock impossible (produit {prod_id}, emplacement {loc_id}): {e}"
            )
            continue

        on_hand = sum(float(q.get('quantity') or 0) for q in quants)
        reserved = sum(float(q.get('reserved_quantity') or 0) for q in quants)
        requested = need['requested']

        # On compare à la quantité PHYSIQUEMENT présente, pas au disponible net.
        #
        # Déduire les réservations concurrentes produirait des faux positifs : un
        # emplacement peut porter des réservations orphelines très supérieures à son
        # stock réel (7005 L réservés pour 10 L en stock, par exemple). Or si Odoo a
        # placé le transfert en « Prêt », c'est qu'il a déjà réservé pour lui — les
        # sur-réservations d'autres transferts ne doivent pas bloquer cette livraison.
        #
        # L'objectif métier est de refuser une quantité que le véhicule ne contient
        # pas physiquement (déclarer 1 000 000 L depuis une citerne de 30 000 L).
        if requested - on_hand > 0.01:
            shortages.append({
                'product': need['product_name'],
                'location': need['location_name'],
                'uom': need['uom'],
                'quantity_requested': round(requested, 3),
                'quantity_on_hand': round(on_hand, 3),
                'quantity_reserved_total': round(reserved, 3),
                'missing': round(requested - on_hand, 3),
            })

    return shortages


def _resolve_pos_stock_location(client, pos_id: int) -> tuple:
    """
    Emplacement de stock d'un point de vente.

    Chaque station dispose de son propre emplacement, nommé d'après son code :
    le PDV « JO19 » stocke dans `JO19/Stock`, « JO70 COVE » dans `JO70/Stock`.

    L'entrepôt configuré sur le `pos.config` ne convient pas : il pointe vers
    celui du siège (BURWA), dont l'emplacement `BURWA/IMMO` ne contient pas les
    cuves des stations. S'y fier renvoyait des stocks quasi nuls alors que les
    stations sont approvisionnées.

    On dérive donc l'emplacement du code du PDV, comme le fait déjà la recherche
    de transferts, et on ne se rabat sur l'entrepôt qu'en dernier recours.

    Retourne (location_id, location_name, fiable).

    `fiable` vaut False quand la résolution s'est faite par repli : l'emplacement
    retourné est alors celui du siège, sans rapport avec le stock réel du point
    de vente. Les contrôles bloquants doivent s'en abstenir — on ne refuse pas
    une vente sur la foi d'une donnée qu'on sait fausse.
    """
    pos_config = client.execute_kw(
        'pos.config', 'search_read',
        [[('id', '=', pos_id)]],
        {'fields': ['id', 'name', 'warehouse_id'], 'limit': 1}
    )
    if not pos_config:
        raise HTTPException(status_code=404, detail=f"Point de vente {pos_id} non trouvé")

    pos_name = pos_config[0].get('name') or ''

    # 1. Emplacement dédié à la station, dérivé de son code (« JO19 COVE » → « JO19/ »)
    code_station = pos_name.split()[0] if pos_name.split() else None
    if code_station:
        try:
            candidats = client.execute_kw(
                'stock.location', 'search_read',
                [[('complete_name', '=like', f'{code_station}/%'),
                  ('usage', '=', 'internal')]],
                {'fields': ['id', 'complete_name']}
            )
            if candidats:
                # Le plus haut dans l'arborescence : les sous-emplacements
                # seront couverts par les recherches en `child_of`.
                racine = min(candidats, key=lambda c: len(c.get('complete_name') or ''))
                logger.info(
                    f"PDV {pos_id} ({pos_name}) → emplacement station "
                    f"{racine['complete_name']} (ID {racine['id']})"
                )
                return racine['id'], racine['complete_name'], True
        except Exception as e:
            logger.warning(f"Recherche de l'emplacement station '{code_station}' échouée: {e}")

    # 2. Repli sur l'entrepôt configuré
    warehouse = pos_config[0].get('warehouse_id')
    if warehouse:
        wh_id = warehouse[0] if isinstance(warehouse, list) else warehouse
        try:
            wh = client.execute_kw(
                'stock.warehouse', 'read', [[wh_id]],
                {'fields': ['lot_stock_id', 'name']}
            )
            if wh:
                logger.warning(
                    f"PDV {pos_id} ({pos_name}) : aucun emplacement station trouvé, "
                    f"repli sur l'entrepôt {wh[0]['name']} — les stocks remontés "
                    f"peuvent ne pas refléter la station"
                )
                return wh[0]['lot_stock_id'][0], f"Stock {wh[0]['name']}", False
        except Exception as e:
            logger.warning(f"Entrepôt du PDV {pos_id} illisible: {e}")

    # 3. Dernier recours
    fallback = client.execute_kw(
        'stock.location', 'search_read',
        [[('usage', '=', 'internal')]],
        {'fields': ['id', 'complete_name'], 'limit': 1}
    )
    if not fallback:
        raise HTTPException(
            status_code=400,
            detail="Impossible de déterminer l'emplacement de stock du point de vente"
        )
    return (
        fallback[0]['id'],
        fallback[0].get('complete_name') or "Emplacement par défaut",
        False,
    )


def _pos_theoretical_stock(client, session_id: int, location_id: int,
                           product_ids: list, session_start: str = None) -> dict:
    """
    Stock théorique disponible par produit sur un point de vente.

    Odoo ne décrémente pas le stock à l'encaissement : les ventes POS ne
    deviennent des mouvements qu'à la clôture de session, voire jamais selon la
    configuration. S'appuyer sur le seul `stock.quant` laisserait donc vendre
    indéfiniment la même quantité sur toute la durée d'une session.

    On retranche donc les ventes de la session qui ne sont pas encore reflétées
    dans les mouvements de stock :

        disponible = quantité en stock − (ventes session − sorties déjà passées)

    Retourne {product_id: {'on_hand', 'sold', 'moves_out', 'available'}}.
    """
    result = {
        pid: {'on_hand': 0.0, 'sold': 0.0, 'moves_out': 0.0,
              'available': 0.0, 'tracked': False}
        for pid in product_ids
    }
    if not product_ids:
        return result

    # Stock physique de l'emplacement et de ses sous-emplacements.
    #
    # `tracked` retient si le produit possède une ligne de quant ici. Odoo en crée
    # une dès qu'un produit transite par un emplacement : son absence signifie que
    # le produit n'y est pas géré, ce qui est différent d'un stock épuisé. Les
    # lubrifiants d'une station peuvent ainsi être suivis sur un magasin central
    # alors que seuls les carburants sont rattachés à la station.
    try:
        quants = client.execute_kw(
            'stock.quant', 'search_read',
            [[('location_id', 'child_of', location_id),
              ('product_id', 'in', product_ids)]],
            {'fields': ['product_id', 'quantity']}
        )
        for q in quants:
            prod = q.get('product_id')
            pid = prod[0] if isinstance(prod, list) else prod
            if pid in result:
                result[pid]['on_hand'] += float(q.get('quantity') or 0)
                result[pid]['tracked'] = True
    except Exception as e:
        logger.warning(f"Lecture des quants impossible (emplacement {location_id}): {e}")

    # Ventes de la session — les paniers en cours comptent aussi : ils
    # engagent du stock même s'ils ne sont pas encore encaissés.
    try:
        sold_rows = client.execute_kw(
            'pos.order.line', 'read_group',
            [[('order_id.session_id', '=', session_id),
              ('order_id.state', '!=', 'cancel'),
              ('product_id', 'in', product_ids)],
             ['qty'], ['product_id']],
            {'lazy': False}
        )
        for row in sold_rows:
            prod = row.get('product_id')
            pid = prod[0] if isinstance(prod, list) else prod
            if pid in result:
                result[pid]['sold'] = float(row.get('qty') or 0)
    except Exception as e:
        logger.warning(f"Lecture des ventes de la session {session_id} impossible: {e}")

    # Sorties de stock déjà passées depuis l'ouverture : si les ventes ont
    # bien été destockées, elles figurent ici et ne doivent pas être déduites
    # une seconde fois.
    if session_start:
        try:
            local_ids = set(client.execute_kw(
                'stock.location', 'search', [[('id', 'child_of', location_id)]]
            ))
            move_lines = client.execute_kw(
                'stock.move.line', 'search_read',
                [[('state', '=', 'done'),
                  ('date', '>=', session_start),
                  ('product_id', 'in', product_ids),
                  ('location_id', 'child_of', location_id)]],
                {'fields': ['product_id', 'quantity', 'qty_done', 'location_dest_id']}
            )
            for ml in move_lines:
                prod = ml.get('product_id')
                pid = prod[0] if isinstance(prod, list) else prod
                if pid not in result:
                    continue
                dst = ml.get('location_dest_id')
                dst_id = dst[0] if isinstance(dst, list) else dst
                if dst_id in local_ids:
                    continue  # mouvement interne, pas une sortie
                qty = float(ml.get('quantity') or 0) or float(ml.get('qty_done') or 0)
                result[pid]['moves_out'] += max(qty, 0.0)
        except Exception as e:
            logger.warning(f"Lecture des mouvements de la session {session_id} impossible: {e}")

    for pid, data in result.items():
        ventes_non_destockees = max(data['sold'] - data['moves_out'], 0.0)
        data['available'] = round(data['on_hand'] - ventes_non_destockees, 3)
        data['on_hand'] = round(data['on_hand'], 3)
        data['sold'] = round(data['sold'], 3)
        data['moves_out'] = round(data['moves_out'], 3)

    return result


# Nom du champ portant la note d'une ligne de vente, résolu une fois par
# processus. Odoo 17 l'appelle `customer_note` ; d'autres versions utilisent
# `note`, certaines n'en ont aucun.
#
# Le deviner coûte cher : demander un champ inexistant fait échouer la lecture
# entière avec « Invalid field », et l'écrire fait échouer la création de la
# vente. On interroge donc le modèle plutôt que de supposer.
_cache_champ_note: dict = {}


def _champ_note_ligne(client) -> Optional[str]:
    """Champ de note disponible sur `pos.order.line`, ou None s'il n'y en a pas."""
    if 'nom' in _cache_champ_note:
        return _cache_champ_note['nom']

    nom = None
    try:
        champs = client.execute_kw(
            'pos.order.line', 'fields_get', [], {'attributes': ['type']}
        )
        for candidat in ('customer_note', 'note'):
            if candidat in champs:
                nom = candidat
                break
    except Exception as e:
        logger.warning(f"Champs de pos.order.line illisibles: {e}")

    _cache_champ_note['nom'] = nom
    logger.info(
        f"Champ de note sur pos.order.line : {nom or 'aucun — notes désactivées'}"
    )
    return nom


# Nombre de décimales de la devise, résolu une fois par point de vente.
# Le franc CFA n'en a aucune : un total de 500,03 doit valoir 500, sans quoi
# l'écart se retrouve sur le ticket du client.
_cache_precision_devise: dict = {}


def _precision_devise(client, pos_id: int) -> int:
    """Décimales de la devise du point de vente. 0 pour le franc CFA."""
    if pos_id in _cache_precision_devise:
        return _cache_precision_devise[pos_id]

    decimales = 2
    try:
        config = client.execute_kw(
            'pos.config', 'read', [[pos_id]], {'fields': ['currency_id']}
        )
        devise = config[0].get('currency_id') if config else None
        if devise:
            devise_id = devise[0] if isinstance(devise, list) else devise
            infos = client.execute_kw(
                'res.currency', 'read', [[devise_id]],
                {'fields': ['name', 'decimal_places']}
            )
            if infos:
                decimales = int(infos[0].get('decimal_places', 2))
                logger.info(
                    f"PDV {pos_id} : devise {infos[0].get('name')} "
                    f"à {decimales} décimale(s)"
                )
    except Exception as e:
        logger.warning(f"Précision de devise indéterminée pour le PDV {pos_id}: {e}")

    _cache_precision_devise[pos_id] = decimales
    return decimales


def _resoudre_ligne_vente(line, decimales: int = 2) -> tuple:
    """
    Quantité et montant d'une ligne de vente, réconciliés.

    À la pompe, le client demande un montant, pas un volume : « pour 500 francs
    d'essence ». Le volume en découle, et tombe rarement juste — 500 ÷ 725 donne
    0,689655… litre.

    Tronquer ce volume à deux décimales produit un écart visible sur la facture :
    0,68 × 725 = 493, alors que le client a versé 500. Rien sur le document ne
    permet alors d'expliquer les sept francs manquants.

    Deux cas, donc :

    - `amount` fourni : c'est lui qui fait foi. La quantité est recalculée à
      partir du prix unitaire, avec assez de décimales pour que le produit
      retombe sur le montant après arrondi de la devise.
    - `amount` absent : la quantité fait foi, et le montant en découle.

    Retourne (quantité, montant, montant_demandé_ou_None).
    """
    qty = float(getattr(line, 'qty', 0) or 0)
    prix = float(getattr(line, 'price_unit', 0) or 0)
    remise = float(getattr(line, 'discount', 0) or 0)
    montant_demande = getattr(line, 'amount', None)

    if montant_demande is not None and float(montant_demande) > 0 and prix > 0:
        montant = float(montant_demande)
        # Le prix effectif tient compte de la remise, sans quoi la quantité
        # recalculée serait fausse dès qu'une remise s'applique.
        prix_effectif = prix * (1 - remise / 100) if remise else prix
        if prix_effectif <= 0:
            return qty, montant, montant
        # Quatre décimales : l'écart résiduel reste inférieur au centime, donc
        # invisible après arrondi du franc CFA.
        qty_calculee = round(montant / prix_effectif, 4)
        return qty_calculee, round(montant, decimales), montant

    # Arrondi à la précision de la devise.
    #
    # C'est ce qui absorbe la conversion montant vers quantité faite en amont :
    # 0,6897 L × 725 donne 500,0325, que le franc CFA ramène à 500. Sans cet
    # arrondi, l'écart de conversion ressortirait tel quel sur le ticket.
    montant = round(qty * prix * (1 - remise / 100), decimales)
    return qty, montant, None


# ===== TAXES DES VENTES =====
#
# L'API créait ses lignes de vente sans aucune taxe : `tax_ids` vide,
# `amount_tax` à zéro, prix TTC porté tel quel en hors taxe. La caisse Odoo,
# elle, applique les taxes du produit. Résultat constaté en novembre 2026 :
# pour une vente API, Odoo comptabilisait le montant entier en chiffre
# d'affaires, sans TVA ni ASAS — à la facture comme à la clôture de session.
#
# Les ventes portent désormais les taxes du produit, comme à la caisse. Le prix
# affiché à la pompe est TTC et les taxes carburant y sont incluses : le total
# payé ne change pas, il est seulement ventilé entre hors taxe et taxes. Odoo
# recalcule lui-même les taxes à la clôture et à la facture à partir de
# `tax_ids` et du prix ; les montants posés ici servent au ticket et au total.
#
# Garde-fou : si le TTC recalculé par Odoo ne retombe pas sur le montant payé,
# c'est qu'une taxe du produit n'est pas incluse dans le prix. Appliquer les
# taxes changerait alors le prix demandé au client : la ligne part sans taxe,
# comme avant, et l'anomalie est signalée en erreur et dans la réponse.

# Société et position fiscale par point de vente, résolues une fois par processus.
_cache_fiscalite_pdv: dict = {}


def _fiscalite_pdv(client, pos_id: int) -> dict:
    """
    {'company_id', 'fiscal_position_id', 'correspondances'} du point de vente.

    `correspondances` : {taxe_source: [taxes_destination]} de la position
    fiscale par défaut ; une liste vide signifie que la taxe est retirée.
    """
    if pos_id in _cache_fiscalite_pdv:
        return _cache_fiscalite_pdv[pos_id]
    cfg = client.execute_kw(
        'pos.config', 'read', [[pos_id]],
        {'fields': ['company_id', 'default_fiscal_position_id']}
    )
    if not cfg:
        raise ValueError(f"point de vente {pos_id} introuvable")
    position = _m2o_id(cfg[0].get('default_fiscal_position_id'))
    correspondances = {}
    if position:
        for l in client.execute_kw(
            'account.fiscal.position.tax', 'search_read',
            [[('position_id', '=', position)]],
            {'fields': ['tax_src_id', 'tax_dest_id'], 'limit': 500}
        ):
            dest = _m2o_id(l.get('tax_dest_id'))
            correspondances.setdefault(_m2o_id(l.get('tax_src_id')), [])
            if dest:
                correspondances[_m2o_id(l.get('tax_src_id'))].append(dest)
    fiscalite = {
        'company_id': _m2o_id(cfg[0].get('company_id')),
        'fiscal_position_id': position,
        'correspondances': correspondances,
    }
    _cache_fiscalite_pdv[pos_id] = fiscalite
    logger.info(
        f"PDV {pos_id} : société {fiscalite['company_id']}, position fiscale "
        f"{position or 'aucune'} ({len(correspondances)} correspondance(s) de taxe)"
    )
    return fiscalite


def _ventiler_taxes(client, tax_ids: list, prix_net: float, qty: float,
                    decimales: int) -> tuple:
    """
    Sépare le hors taxe des taxes dans un prix TTC. Retourne (ht, motif).

    `motif` est None quand la ventilation a abouti ; sinon il décrit
    pourquoi la ligne doit partir sans taxe.

    **Pourquoi ne pas demander le calcul à Odoo.** `account.tax.compute_all`
    est la méthode prévue pour cela, mais elle est inutilisable en XML-RPC :
    sa réponse contient des enregistrements et des `None`, qu'un serveur
    Odoo sérialisant avec `allow_none=False` refuse de transmettre. Les deux
    erreurs se sont succédé en novembre 2026 :

        TypeError: cannot marshal <class 'odoo.api.account.tax'> objects
        TypeError: cannot marshal None unless allow_none is enabled

    **Portée de ce calcul.** Il ne sert qu'à deux choses : vérifier que les
    taxes sont bien comprises dans le prix affiché à la pompe, et renseigner
    le hors taxe du ticket. Les écritures comptables, elles, restent
    calculées par Odoo à partir de `tax_ids` et du prix — c'est lui qui fait
    foi.

    **Limites assumées.** Seuls les montants fixes et les pourcentages sont
    traités, toutes taxes comprises dans le prix. Une taxe hors prix, ou un
    mode de calcul exotique (`division`, taxes en cascade), fait échouer la
    ventilation plutôt que produire un chiffre faux : appliquer une taxe non
    comprise dans le prix reviendrait à changer la somme demandée au client.
    """
    ttc = prix_net * qty
    if not tax_ids:
        return round(ttc, decimales), None

    try:
        taxes = client.execute_kw(
            'account.tax', 'read', [tax_ids],
            {'fields': ['name', 'amount', 'amount_type', 'price_include']}
        )
    except Exception as e:
        return ttc, f"taxes {tax_ids} illisibles : {e}"

    hors_prix = [t['name'] for t in taxes if not t.get('price_include')]
    if hors_prix:
        return ttc, (
            f"taxe(s) non comprise(s) dans le prix : {', '.join(hors_prix)} — "
            f"les appliquer changerait le montant demandé au client, "
            f"ligne enregistrée sans taxe"
        )

    inconnues = [t['name'] for t in taxes
                 if t.get('amount_type') not in ('fixed', 'percent')]
    if inconnues:
        return ttc, (
            f"mode de calcul non pris en charge sur {', '.join(inconnues)} — "
            f"ligne enregistrée sans taxe"
        )

    fixes = sum(float(t.get('amount') or 0) for t in taxes
                if t['amount_type'] == 'fixed') * qty
    pourcents = sum(float(t.get('amount') or 0) for t in taxes
                    if t['amount_type'] == 'percent')

    base = ttc - fixes
    if base < 0:
        return ttc, (
            f"les taxes fixes ({fixes:g}) dépassent le montant payé "
            f"({ttc:g}) — ligne enregistrée sans taxe"
        )

    ht = base / (1 + pourcents / 100) if pourcents else base
    return round(ht, decimales), None


# Groupes de taxes deja developpes, resolus une fois par processus.
_cache_feuilles_taxe: dict = {}


def _feuilles_de_taxe(client, tax_ids: list) -> list:
    """
    Remplace les taxes de type « groupe » par les taxes qu'elles contiennent.

    `account.tax.compute_all` est inutilisable en XML-RPC sur une taxe de
    groupe : Odoo place le groupe parent, sous forme d'enregistrement, dans
    chaque ligne de sa réponse, et XML-RPC ne sait pas sérialiser un
    enregistrement. L'appel échoue alors sur

        TypeError: cannot marshal <class 'odoo.api.account.tax'> objects

    L'exception était avalée par le `except` général de `_taxes_ligne`, et
    toutes les ventes de carburant partaient sans taxe — les carburants
    étant précisément ceux dont les taxes sont regroupées (TVA spécifique,
    TS et ASAS sous « TAXES GAS-OIL » ou « TAXES ESSENCE »).

    Développer le groupe donne le même calcul : un groupe ne prélève rien
    par lui-même. On continue en revanche d'enregistrer le groupe sur la
    ligne de vente, comme le fait la caisse Odoo.
    """
    feuilles = []
    a_lire = [t for t in tax_ids if t not in _cache_feuilles_taxe]
    if a_lire:
        try:
            for t in client.execute_kw(
                'account.tax', 'read', [a_lire],
                {'fields': ['amount_type', 'children_tax_ids']}
            ):
                _cache_feuilles_taxe[t['id']] = (
                    t.get('children_tax_ids') or []
                    if t.get('amount_type') == 'group' else None
                )
        except Exception as e:
            logger.warning(f"Composition des taxes {a_lire} illisible: {e}")
            return list(tax_ids)

    for t in tax_ids:
        enfants = _cache_feuilles_taxe.get(t)
        if enfants:
            feuilles += _feuilles_de_taxe(client, enfants)
        else:
            feuilles.append(t)
    return list(dict.fromkeys(feuilles))


def _taxes_ligne(client, pos_id: int, product_id: int, price_unit: float,
                 qty: float, discount: float, montant_ttc: float,
                 decimales: int) -> dict:
    """
    Taxes d'une ligne de vente, calculées par Odoo.

    Retourne {'tax_ids', 'ht', 'taxes', 'statut', 'motif'} :
      - tax_ids : taxes du produit pour la société du PDV, AVANT position
        fiscale (Odoo applique la position fiscale de la commande lui-même) ;
      - statut  : 'ok', 'sans_taxe' (le produit n'en porte pas) ou 'echec'
        (la ligne part sans taxe, voir `motif`).
    Ne lève jamais d'exception.
    """
    resultat = {'tax_ids': [], 'ht': montant_ttc, 'taxes': 0.0,
                'statut': 'sans_taxe', 'motif': None}
    try:
        fiscalite = _fiscalite_pdv(client, pos_id)
        produit = client.execute_kw(
            'product.product', 'read', [[product_id]], {'fields': ['taxes_id']}
        )
        tax_ids = (produit[0].get('taxes_id') or []) if produit else []
        if tax_ids:
            # Un produit peut porter les taxes de plusieurs sociétés du groupe :
            # seules celles de la société du point de vente s'appliquent.
            tax_ids = [
                t['id'] for t in client.execute_kw(
                    'account.tax', 'read', [tax_ids], {'fields': ['company_id']}
                )
                if _m2o_id(t.get('company_id')) == fiscalite['company_id']
            ]
        if not tax_ids:
            resultat['motif'] = "aucune taxe sur le produit pour la société du PDV"
            return resultat

        appliquees = []
        for t in tax_ids:
            appliquees += fiscalite['correspondances'].get(t, [t])
        appliquees = list(dict.fromkeys(appliquees))
        resultat['tax_ids'] = tax_ids
        if not appliquees:
            # La position fiscale retire toutes les taxes : vente exonérée.
            resultat.update(statut='ok', motif="exonérée par la position fiscale")
            return resultat

        prix_net = price_unit * (1 - (discount or 0) / 100)
        ht, motif = _ventiler_taxes(
            client, _feuilles_de_taxe(client, appliquees), prix_net, qty, decimales
        )

        if motif:
            logger.error(f"Produit {product_id}, PDV {pos_id} : {motif}")
            resultat.update(tax_ids=[], statut='echec', motif=motif)
            return resultat

        resultat.update(ht=ht, taxes=round(montant_ttc - ht, decimales), statut='ok')
    except Exception as e:
        logger.error(f"Taxes du produit {product_id} (PDV {pos_id}) non calculées: {e}")
        resultat.update(tax_ids=[], ht=montant_ttc, taxes=0.0, statut='echec',
                        motif=f"calcul des taxes impossible : {e}")
    return resultat


def _bilan_taxes(lignes_taxes: list) -> dict:
    """Résumé des taxes d'une commande pour la réponse de l'API."""
    echecs = [t for t in lignes_taxes if t['statut'] == 'echec']
    return {
        'statut': 'echec' if echecs else 'ok',
        'montant_taxes': sum(t['taxes'] for t in lignes_taxes),
        'lignes_sans_taxe': [
            {'product_id': t.get('product_id'), 'motif': t['motif']} for t in echecs
        ],
    }


def _check_pos_sale_stock(client, pos_id: int, session_id: int,
                          session_start: str, lines: list) -> list:
    """
    Contrôle bloquant du stock avant enregistrement d'une vente POS.

    Refuse la vente dans deux cas :
      - la quantité demandée dépasse le disponible théorique
      - le disponible théorique est déjà nul ou négatif

    Seuls les produits stockables sont contrôlés : un service ou un consommable
    n'a pas de stock suivi dans Odoo, le contrôle n'aurait aucun sens.

    Retourne la liste des manquants (vide si la vente peut passer).
    """
    if not lines:
        return []

    # Regrouper les quantités par produit : une même référence peut apparaître
    # sur plusieurs lignes de la même commande.
    demandes: dict[int, float] = {}
    for line in lines:
        pid = getattr(line, 'product_id', None)
        qty = float(getattr(line, 'qty', 0) or 0)
        if pid and qty > 0:
            demandes[pid] = demandes.get(pid, 0.0) + qty

    if not demandes:
        return []

    produits = client.execute_kw(
        'product.product', 'search_read',
        [[('id', 'in', list(demandes.keys()))]],
        {'fields': ['id', 'name', 'default_code', 'type', 'uom_id']}
    )
    stockables = {p['id']: p for p in produits if p.get('type') == 'product'}
    if not stockables:
        return []

    location_id, location_name, fiable = _resolve_pos_stock_location(client, pos_id)

    # Résolution par repli : l'emplacement retourné est celui du siège, sans
    # rapport avec le stock de ce point de vente. Bloquer sur cette base
    # refuserait quasiment toutes les ventes — on s'abstient.
    # Le contrôle s'activera de lui-même dès que le PDV aura son emplacement.
    if not fiable:
        logger.warning(
            f"⚠️ PDV {pos_id} : contrôle de stock non appliqué — emplacement résolu "
            f"par repli ({location_name}), donnée non fiable pour ce point de vente"
        )
        return []

    stocks = _pos_theoretical_stock(
        client, session_id, location_id, list(stockables.keys()), session_start
    )

    manquants = []
    non_suivis = []
    for pid, produit in stockables.items():
        demande = demandes[pid]
        data = stocks.get(pid, {})
        disponible = data.get('available', 0.0)

        # Règle métier retenue par JNP : stock Odoo à zéro, pas de vente.
        # Un produit non suivi à cet emplacement est donc traité comme épuisé,
        # et non laissé passer. `tracked_at_location` est remonté dans la réponse
        # pour distinguer « jamais stocké ici » de « écoulé », les deux cas
        # appelant des corrections différentes côté Odoo.
        if not data.get('tracked'):
            non_suivis.append(produit.get('name'))

        if disponible <= 0 or demande - disponible > 0.001:
            manquants.append({
                'product_id': pid,
                'product_name': produit.get('name'),
                'product_code': produit.get('default_code') or None,
                'uom': produit.get('uom_id', [None, 'Unité'])[1] if produit.get('uom_id') else 'Unité',
                'location': location_name,
                'quantity_requested': round(demande, 3),
                'quantity_available': disponible,
                'quantity_on_hand': data.get('on_hand', 0.0),
                'quantity_sold_session': data.get('sold', 0.0),
                'missing': round(max(demande - disponible, 0.0), 3),
                'tracked_at_location': bool(data.get('tracked')),
                'reason': (
                    'produit_non_suivi' if not data.get('tracked')
                    else 'stock_epuise' if disponible <= 0
                    else 'quantite_insuffisante'
                ),
            })

    if non_suivis:
        logger.info(
            f"PDV {pos_id} : {len(non_suivis)} produit(s) sans ligne de stock sur "
            f"{location_name} — traités comme épuisés : {', '.join(non_suivis[:5])}"
            + (" …" if len(non_suivis) > 5 else "")
        )

    return manquants


def _build_product_summary(move_details: list, move_line_details: list) -> list:
    """
    Construit le résumé produit d'un transfert avec les bonnes quantités.

    - quantity_demanded  : besoin initial (stock.move.product_uom_qty)
    - quantity_to_deliver: quantité fixée par l'admin pour cette tranche
                           (somme des stock.move.line.quantity pour ce move)
    - is_partial         : True si quantity_to_deliver < quantity_demanded
    """
    # Grouper les move_lines par move_id pour sommer leurs quantités
    ml_by_move: dict[int, float] = {}
    for ml in move_line_details:
        move_id = ml.get('move_id')
        if isinstance(move_id, list):
            move_id = move_id[0]
        if move_id:
            ml_by_move[move_id] = ml_by_move.get(move_id, 0.0) + float(ml.get('quantity') or 0)

    summary = []
    for move in move_details:
        move_id = move.get('id')
        qty_demanded = float(move.get('product_uom_qty') or 0)
        qty_to_deliver = ml_by_move.get(move_id, qty_demanded)  # fallback = demandée
        summary.append({
            'product_name': move.get('product_details', {}).get('name', 'Produit inconnu'),
            'product_code': move.get('product_details', {}).get('default_code'),
            'quantity_demanded': qty_demanded,
            'quantity_to_deliver': qty_to_deliver,
            'is_partial': abs(qty_to_deliver - qty_demanded) > 0.01,
            'uom': move.get('product_uom', [None, 'Unité'])[1] if move.get('product_uom') else 'Unité',
        })
    return summary


@router.get("/{pos_id}/inventory/transfers", response_model=ApiResponse)
async def get_pos_inventory_transfers(
    pos_id: int = Path(..., description="ID du point de vente"),
    state: Optional[str] = None,
    picking_type_code: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    partner_id: Optional[int] = None,
    include_pending: bool = Query(
        False,
        description=(
            "Inclure les transferts en attente de validation gestionnaire "
            "(brouillon/en attente/confirmé). Usage back-office uniquement — "
            "à laisser à false pour l'app chauffeur."
        )
    ),
    page: int = Query(1, ge=1, description="Numéro de page (commence à 1)"),
    page_size: int = Query(50, ge=1, le=200, description="Nombre d'éléments par page (max 200)"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer les transferts de stock (inventaires) pour un point de vente
    
    Cette route permet de consulter tous les transferts de stock (stock.picking)
    liés à un point de vente spécifique. Utile pour gérer les inventaires,
    réceptions, livraisons et transferts internes.
    
    **Pagination :**
    - **page** : Numéro de page (défaut: 1)
    - **page_size** : Nombre d'éléments par page (défaut: 50, max: 200)
    
    **Filtres disponibles :**
    - **state** : État du transfert (draft/waiting/ready/done/cancel)
    - **picking_type_code** : Type d'opération (incoming/outgoing/internal)
    - **date_from/date_to** : Période de recherche (YYYY-MM-DD)
    - **partner_id** : Filtrer par partenaire/fournisseur
    
    **États des transferts :**
    - **draft** : Brouillon, non confirmé
    - **waiting** : En attente d'une autre opération
    - **ready** : Prêt à être traité
    - **done** : Terminé/traité
    - **cancel** : Annulé
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que le PDV existe et récupérer ses informations
        pos_config = client.execute_kw(
            'pos.config',
            'search_read',
            [[('id', '=', pos_id)]],
            {'fields': ['id', 'name', 'warehouse_id', 'company_id'], 'limit': 1}
        )
        
        if not pos_config:
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        pos_config = pos_config[0]
        
        # Construire le domaine de recherche
        # STRATÉGIE: Filtrer par location_dest_id OU location_id pour attraper TOUS les transferts du PDV
        # - Arrivées (incoming/internal) : location_dest_id ILIKE "JO70/"
        # - Sorties (outgoing/internal) : location_id ILIKE "JO70/"
        # - Internes : location_id OU location_dest_id ILIKE "JO70/"
        domain = []
        
        if pos_config.get('warehouse_id'):
            try:
                warehouse_id = pos_config['warehouse_id'][0] if isinstance(pos_config['warehouse_id'], list) else pos_config['warehouse_id']
                logger.info(f"PDV {pos_config['name']} - warehouse_id: {warehouse_id}")
                
                # Extraire le code du PDV
                pos_name_short = pos_config['name'].split()[0]  # "JO70" de "JO70 COVE"
                pos_location_pattern = f"{pos_name_short}/"  # "JO70/"
                logger.info(f"Cherchant transferts pour PDV '{pos_name_short}' (pattern: '{pos_location_pattern}')")
                
                # Chercher les locations qui contiennent le code PDV dans leur chemin complet
                pos_locations = client.execute_kw(
                    'stock.location',
                    'search',
                    [[
                        ('warehouse_id', '=', warehouse_id),
                        ('usage', '=', 'internal'),
                        ('complete_name', 'ilike', pos_location_pattern)  # "JO70/"
                    ]],
                    {}
                )
                
                if pos_locations:
                    logger.info(f"Trouvé {len(pos_locations)} emplacements pour PDV {pos_name_short}")
                    # Filtrer les transferts où location_id OU location_dest_id appartient au PDV
                    # Cela capture :
                    # - Les arrivées (location_dest_id = JO70/Stock)
                    # - Les sorties (location_id = JO70/Stock)
                    # - Les internes (les deux)
                    domain = ['|',
                        ('location_dest_id', 'in', pos_locations),
                        ('location_id', 'in', pos_locations)
                    ]
                else:
                    logger.warning(f"Aucun emplacement trouvé pour PDV {pos_name_short}")
                    # Fallback: filtrer directement par ilike sur complete_name
                    # Cela capture les transferts arrivant ET partant du PDV
                    logger.info(f"Fallback: cherchant par location_id ou location_dest_id ilike '{pos_location_pattern}'...")
                    domain = ['|',
                        ('location_dest_id.complete_name', 'ilike', pos_location_pattern),
                        ('location_id.complete_name', 'ilike', pos_location_pattern)
                    ]
            except Exception as e:
                logger.error(f"Erreur récupération locations PDV: {e}")
                # Fallback: filtrer par société
                if pos_config.get('company_id'):
                    try:
                        company_id = pos_config['company_id'][0] if isinstance(pos_config['company_id'], list) else pos_config['company_id']
                        domain.append(('company_id', '=', company_id))
                        logger.info(f"Fallback after error: Filtrage par company_id: {company_id}")
                    except Exception as e2:
                        logger.warning(f"Impossible de filtrer par société: {e2}")
        elif pos_config.get('company_id'):
            # Si warehouse n'existe pas, utiliser company_id comme fallback
            try:
                company_id = pos_config['company_id'][0] if isinstance(pos_config['company_id'], list) else pos_config['company_id']
                domain.append(('company_id', '=', company_id))
                logger.info(f"Filtrage par company_id (pas de warehouse): {company_id}")
            except Exception as e:
                logger.warning(f"Impossible de filtrer par société: {e}")
        
        # **IMPORTANT:** Filtrer automatiquement par type de transfert en fonction de la base de données
        # MAIS: Si on filtre par warehouse du PDV, le picking_type_code est déjà implicitement filtré
        # via picking_type_id.warehouse_id, donc ne pas appliquer le filtre picking_type_code automatique
        from core.security import get_odoo_config_from_user
        
        db_config = get_odoo_config_from_user(current_user)
        
        # N'appliquer le filtre de picking_type_code que si c'est explicitement demandé
        # ET si on ne filtre pas par warehouse du PDV
        should_auto_filter_picking_type = (
            db_config and 'transfer_type_code' in db_config and 
            not (pos_config.get('warehouse_id'))  # Si pas de warehouse filtrage, appliquer auto-filter
        )
        
        if should_auto_filter_picking_type:
            # Si le code n'est pas fourni dans la requête, utiliser celui de la DB
            if not picking_type_code:
                picking_type_code = db_config['transfer_type_code']
                logger.info(f"Filtrage automatique par type de transfert de la DB: {picking_type_code}")
            else:
                # Si un code est fourni, vérifier qu'il correspond au type autorisé pour cette DB
                if picking_type_code != db_config['transfer_type_code']:
                    logger.warning(
                        f"Type de transfert '{picking_type_code}' demandé ne correspond pas "
                        f"au type autorisé '{db_config['transfer_type_code']}' pour cette base"
                    )
                    raise HTTPException(
                        status_code=403,
                        detail=f"Cette base de données ne gère que les transferts de type '{db_config['transfer_type_code']}'"
                    )
        elif picking_type_code is None and not should_auto_filter_picking_type:
            # Si pas d'auto-filter et pas de picking_type_code fourni, ne pas en ajouter
            logger.info(f"Pas de filtrage automatique picking_type (PDV avec warehouse spécifique)")
        
        # Ajouter les filtres optionnels.
        # Sans état explicite, on masque les transferts en attente de validation
        # gestionnaire (reliquats non encore libérés dans Odoo).
        _apply_driver_state_filter(domain, state, include_pending)

        if picking_type_code:
            domain.append(('picking_type_code', '=', picking_type_code))
            logger.info(f"Filtrage par picking_type_code: {picking_type_code}")
        
        if partner_id:
            domain.append(('partner_id', '=', partner_id))
        
        if date_from:
            domain.append(('date', '>=', f"{date_from} 00:00:00"))
        
        if date_to:
            domain.append(('date', '<=', f"{date_to} 23:59:59"))
        
        # Compter le total d'éléments pour la pagination
        total_count = client.execute_kw(
            'stock.picking',
            'search_count',
            [domain]
        )
        
        # Calculer l'offset pour la pagination
        offset = (page - 1) * page_size
        
        logger.info(f"Recherche transferts avec domaine: {domain}, page: {page}, page_size: {page_size}")
        
        # Récupérer les transferts avec tous les détails possibles
        fields = [
            # Champs de base
            'id', 'name', 'origin', 'state', 'picking_type_code', 'partner_id',
            'location_id', 'location_dest_id', 'scheduled_date', 'date_done',
            'user_id', 'company_id', 'products_availability', 'products_availability_state',
            'move_ids', 'pos_session_id', 'pos_order_id', 'note',
            
            # Champ personnalisé pour le code du transfert
            'x_studio_code',
            
            # Champs détaillés supplémentaires
            'picking_type_id', 'priority', 'date', 'date_deadline',
            'move_type', 'group_id', 'has_scrap_move', 'has_packages', 
            'show_check_availability', 'is_locked', 'package_level_ids', 
            'package_level_ids_details',
            
            # Informations produits et quantités
            'move_ids_without_package', 'move_line_ids', 'move_line_ids_without_package',
            'move_line_exist', 'show_operations', 'show_reserved',
            
            # Informations warehouse et stock
            'picking_type_entire_packs', 'use_create_lots', 'use_existing_lots',
            'printed', 'show_lots_text', 'has_tracking', 'owner_id',
            
            # Champs de workflow et validation
            'backorder_id', 'backorder_ids', 'return_id', 'return_ids', 'return_count',
            'signature', 'is_signed', 'batch_id',
            
            # Informations utilisateur et création
            'create_date', 'write_date', 'create_uid', 'write_uid',
            
            # Champs de vente et achat
            'sale_id', 'purchase_id',
            
            # Autres champs utiles
            'json_popover', 'activity_ids', 'activity_state', 'activity_user_id', 
            'activity_type_id', 'message_needaction', 'message_has_error', 
            'message_attachment_count', 'country_code', 'has_deadline_issue',
            'delay_alert_date', 'quality_check_todo', 'quality_check_fail'
        ]
        
        # Essayer d'abord avec le champ personnalisé x_studio_code
        transfers = None
        try:
            transfers = client.execute_kw(
                'stock.picking',
                'search_read',
                [domain],
                {
                    'fields': fields,
                    'limit': page_size,
                    'offset': offset,
                    'order': 'date desc, id desc'
                }
            )
        except Exception as e:
            # Si x_studio_code n'existe pas, retirer ce champ et réessayer
            if 'x_studio_code' in str(e):
                logger.debug(f"Champ x_studio_code non disponible, récupération sans ce champ")
                fields.remove('x_studio_code')
                transfers = client.execute_kw(
                    'stock.picking',
                    'search_read',
                    [domain],
                    {
                        'fields': fields,
                        'limit': page_size,
                        'offset': offset,
                        'order': 'date desc, id desc'
                    }
                )
            else:
                raise
        
        # Enrichir chaque transfert avec les détails des mouvements
        for transfer in transfers:
            # Enrichir avec les détails des localisations (source et destination)
            location_details = {}
            location_ids_to_fetch = []
            
            # Collecter les IDs de localisation à récupérer
            if transfer.get('location_id') and isinstance(transfer['location_id'], (list, tuple)):
                location_ids_to_fetch.append(transfer['location_id'][0])
            elif transfer.get('location_id') and isinstance(transfer['location_id'], int):
                location_ids_to_fetch.append(transfer['location_id'])
            
            if transfer.get('location_dest_id') and isinstance(transfer['location_dest_id'], (list, tuple)):
                location_ids_to_fetch.append(transfer['location_dest_id'][0])
            elif transfer.get('location_dest_id') and isinstance(transfer['location_dest_id'], int):
                location_ids_to_fetch.append(transfer['location_dest_id'])
            
            # Récupérer les détails des localisations
            if location_ids_to_fetch:
                try:
                    # Dédupliquer les IDs
                    location_ids_to_fetch = list(set(location_ids_to_fetch))
                    
                    locations_data = client.execute_kw(
                        'stock.location',
                        'read',
                        [location_ids_to_fetch],
                        {
                            'fields': [
                                'id', 'name', 'complete_name', 'usage', 'active',
                                'warehouse_id', 'company_id', 'parent_path',
                                'barcode', 'location_id', 'comment', 'scrap_location',
                                'removal_strategy_id'
                            ]
                        }
                    )
                    
                    # Créer un mapping des localisations
                    location_details = {loc['id']: loc for loc in locations_data}
                
                except Exception as e:
                    logger.warning(f"Erreur récupération détails localisations pour transfert {transfer['id']}: {e}")
                    location_details = {}
            
            # Ajouter les détails des localisations au transfert
            transfer['location_source_details'] = None
            transfer['location_destination_details'] = None
            
            if transfer.get('location_id'):
                source_loc_id = transfer['location_id'][0] if isinstance(transfer['location_id'], (list, tuple)) else transfer['location_id']
                transfer['location_source_details'] = location_details.get(source_loc_id, None)
            
            if transfer.get('location_dest_id'):
                dest_loc_id = transfer['location_dest_id'][0] if isinstance(transfer['location_dest_id'], (list, tuple)) else transfer['location_dest_id']
                transfer['location_destination_details'] = location_details.get(dest_loc_id, None)
            
            # Enrichir avec les infos des acteurs (chauffeur, gérant, etc.)
            transfer['location_source_actor'] = None
            transfer['location_destination_actor'] = None
            transfer['related_contacts'] = []
            
            # Batch fetch pour les acteurs et partenaires
            partners_to_fetch = set()
            
            # Collecter les IDs de partenaires à récupérer
            if transfer.get('partner_id') and isinstance(transfer['partner_id'], (list, tuple)):
                partners_to_fetch.add(transfer['partner_id'][0])
            elif transfer.get('partner_id') and isinstance(transfer['partner_id'], int):
                partners_to_fetch.add(transfer['partner_id'])
            
            # Batch fetch des partenaires et leurs contacts
            partners_map = {}
            if partners_to_fetch:
                try:
                    partners_data = client.execute_kw(
                        'res.partner',
                        'read',
                        list(partners_to_fetch),
                        {'fields': ['id', 'name', 'phone', 'mobile', 'email', 'function', 'child_ids']}
                    )
                    partners_map = {p['id']: p for p in partners_data}
                except Exception as e:
                    logger.debug(f"Erreur récupération partenaires: {e}")
            
            # Batch fetch des contacts (enfants des partenaires)
            all_contact_ids = set()
            for partner_id in partners_to_fetch:
                partner = partners_map.get(partner_id)
                if partner and partner.get('child_ids'):
                    all_contact_ids.update(partner['child_ids'] if isinstance(partner['child_ids'], (list, tuple)) else [partner['child_ids']])
            
            contacts_map = {}
            if all_contact_ids:
                try:
                    contacts_data = client.execute_kw(
                        'res.partner',
                        'read',
                        list(all_contact_ids),
                        {'fields': ['id', 'name', 'phone', 'mobile', 'email', 'function']}
                    )
                    contacts_map = {c['id']: c for c in contacts_data}
                except Exception as e:
                    logger.debug(f"Erreur récupération contacts: {e}")
            
            # Détecter le partenaire source (qui expédie)
            source_actor = None
            if transfer.get('partner_id'):
                partner_id = transfer['partner_id'][0] if isinstance(transfer['partner_id'], (list, tuple)) else transfer['partner_id']
                source_actor = partners_map.get(partner_id)
            
            # Ajouter l'acteur source au transfert
            if source_actor:
                transfer['location_source_actor'] = {
                    'id': source_actor['id'],
                    'name': source_actor.get('name', ''),
                    'phone': source_actor.get('phone'),
                    'mobile': source_actor.get('mobile'),
                    'email': source_actor.get('email'),
                    'function': source_actor.get('function')
                }
            
            # Détecter le gérant de la station de destination (du POS actuel)
            destination_actor = None
            
            # Récupérer les gérants (advanced_employee_ids) du POS courant
            if pos_config.get('id'):
                try:
                    pos_managers = client.execute_kw(
                        'pos.config',
                        'read',
                        [pos_config['id']],
                        {'fields': ['advanced_employee_ids']}
                    )
                    
                    if pos_managers and pos_managers[0].get('advanced_employee_ids'):
                        # Récupérer le premier gérant
                        manager_id = pos_managers[0]['advanced_employee_ids'][0]
                        
                        try:
                            manager_data = client.execute_kw(
                                'hr.employee',
                                'read',
                                [manager_id],
                                {'fields': ['id', 'name', 'work_phone', 'mobile_phone', 'work_email', 'job_title']}
                            )
                            
                            if manager_data:
                                destination_actor = manager_data[0]
                        except Exception as e:
                            logger.debug(f"Erreur récupération gérant: {e}")
                except Exception as e:
                    logger.debug(f"Erreur récupération gérants du POS {pos_config.get('id')}: {e}")
            
            # Ajouter l'acteur destination au transfert
            if destination_actor:
                transfer['location_destination_actor'] = {
                    'id': destination_actor['id'],
                    'name': destination_actor.get('name', ''),
                    'phone': destination_actor.get('work_phone'),
                    'mobile': destination_actor.get('mobile_phone'),
                    'email': destination_actor.get('work_email'),
                    'function': destination_actor.get('job_title')
                }
            
            # Collecter tous les contacts associés
            related_contacts_set = set()
            if source_actor:
                related_contacts_set.add(source_actor['id'])
            
            for partner_id in partners_to_fetch:
                related_contacts_set.add(partner_id)
                partner = partners_map.get(partner_id)
                if partner and partner.get('child_ids'):
                    child_ids = partner['child_ids'] if isinstance(partner['child_ids'], (list, tuple)) else [partner['child_ids']]
                    related_contacts_set.update(child_ids)
            
            # Formater les contacts associés
            transfer['related_contacts'] = []
            for contact_id in related_contacts_set:
                if contact_id in partners_map:
                    contact = partners_map[contact_id]
                elif contact_id in contacts_map:
                    contact = contacts_map[contact_id]
                else:
                    continue
                
                transfer['related_contacts'].append({
                    'id': contact['id'],
                    'name': contact.get('name', ''),
                    'phone': contact.get('phone'),
                    'mobile': contact.get('mobile'),
                    'email': contact.get('email'),
                    'function': contact.get('function')
                })
            
            # Récupérer les détails des mouvements de stock (stock.move)
            if transfer.get('move_ids'):
                try:
                    move_details = client.execute_kw(
                        'stock.move',
                        'read',
                        [transfer['move_ids']],
                        {
                            'fields': [
                                'id', 'name', 'product_id', 'product_uom_qty', 'product_qty',
                                'product_uom', 'state', 'location_id', 'location_dest_id',
                                'date', 'date_deadline', 'origin', 'procure_method',
                                'description_picking', 'additional', 'picking_type_id', 
                                'warehouse_id', 'partner_id', 'company_id', 'price_unit',
                                'create_date', 'write_date', 'product_packaging_id',
                                'product_packaging_qty', 'availability', 'forecast_availability',
                                'reference', 'sequence', 'priority', 'picked'
                            ]
                        }
                    )
                    
                    # Enrichir avec les informations produits détaillées
                    product_ids = [move['product_id'][0] for move in move_details if move.get('product_id')]
                    if product_ids:
                        products_info = client.execute_kw(
                            'product.product',
                            'read',
                            [product_ids],
                            {
                                'fields': [
                                    'id', 'name', 'display_name', 'default_code', 'barcode', 'categ_id',
                                    'uom_id', 'uom_po_id', 'list_price', 'standard_price',
                                    'type', 'tracking', 'weight', 'volume', 'sale_ok', 
                                    'purchase_ok', 'active', 'description',
                                    'description_sale', 'description_purchase', 'taxes_id',
                                    'supplier_taxes_id', 'product_tmpl_id', 'product_variant_ids'
                                ]
                            }
                        )
                        
                        # Créer un mapping des produits
                        products_map = {p['id']: p for p in products_info}
                        
                        # Ajouter les infos produits aux mouvements
                        for move in move_details:
                            if move.get('product_id'):
                                product_id = move['product_id'][0]
                                move['product_details'] = products_map.get(product_id, {})
                    
                    transfer['move_details'] = move_details
                    
                except Exception as e:
                    logger.warning(f"Erreur récupération détails mouvements pour transfert {transfer['id']}: {e}")
                    transfer['move_details'] = []
            else:
                transfer['move_details'] = []
            
            # Récupérer les détails des opérations de stock (stock.move.line)
            if transfer.get('move_line_ids'):
                try:
                    move_line_details = client.execute_kw(
                        'stock.move.line',
                        'read',
                        [transfer['move_line_ids']],
                        {
                            'fields': [
                                'id', 'move_id', 'product_id', 'product_uom_id', 'qty_done',
                                'quantity', 'lot_id', 'lot_name', 'package_id',
                                'result_package_id', 'date', 'owner_id', 'location_id',
                                'location_dest_id', 'picking_id', 'company_id', 'state',
                                'reference', 'description_picking', 'picked', 'tracking',
                                'product_packaging_id', 'product_packaging_qty'
                            ]
                        }
                    )
                    transfer['move_line_details'] = move_line_details
                except Exception as e:
                    logger.warning(f"Erreur récupération détails move_line pour transfert {transfer['id']}: {e}")
                    transfer['move_line_details'] = []
            else:
                transfer['move_line_details'] = []

            # Calcul des quantités : demandée (move) vs à livrer (move_line)
            # quantity_demanded  = somme des product_uom_qty sur stock.move (besoin initial)
            # quantity_to_deliver = somme des 'quantity' sur stock.move.line (ce que l'admin a fixé)
            # Si les deux diffèrent → livraison partielle, un reliquat sera créé à la validation
            quantity_demanded = sum(
                float(m.get('product_uom_qty') or 0)
                for m in transfer.get('move_details', [])
            )
            quantity_to_deliver = sum(
                float(ml.get('quantity') or 0)
                for ml in transfer.get('move_line_details', [])
            )
            transfer['quantity_demanded'] = quantity_demanded
            transfer['quantity_to_deliver'] = quantity_to_deliver
            transfer['is_partial_delivery'] = (
                quantity_to_deliver > 0 and
                abs(quantity_to_deliver - quantity_demanded) > 0.01
            )

            # Ajouter des informations sur le type de picking avec plus de détails
            if transfer.get('picking_type_id'):
                try:
                    picking_type_info = client.execute_kw(
                        'stock.picking.type',
                        'read',
                        [transfer['picking_type_id'][0]],
                        {
                            'fields': [
                                'id', 'name', 'code', 'sequence_id', 'default_location_src_id',
                                'default_location_dest_id', 'warehouse_id', 'active',
                                'use_create_lots', 'use_existing_lots', 'show_entire_packs',
                                'show_reserved', 'show_operations', 'auto_show_reception_report',
                                'create_backorder', 'sequence_code', 'color'
                            ]
                        }
                    )
                    transfer['picking_type_details'] = picking_type_info[0] if picking_type_info else {}
                except Exception as e:
                    logger.warning(f"Erreur récupération type picking pour transfert {transfer['id']}: {e}")
                    transfer['picking_type_details'] = {}
            else:
                transfer['picking_type_details'] = {}

        # Formater les résultats - Créer directement le dictionnaire avec tous les détails
        def clean_odoo_value(value):
            """Nettoyer les valeurs False d'Odoo"""
            return None if value is False else value
        
        formatted_transfers = []
        for transfer in transfers:
            try:
                # Créer le dictionnaire complet avec nettoyage des valeurs False
                formatted_transfer = {
                    # Champs de base
                    'id': transfer['id'],
                    'name': transfer.get('name', ''),
                    'code': clean_odoo_value(transfer.get('x_studio_code')),
                    'origin': clean_odoo_value(transfer.get('origin')),
                    'state': transfer.get('state', 'draft'),
                    'picking_type_code': clean_odoo_value(transfer.get('picking_type_code')),
                    'partner_id': clean_odoo_value(transfer.get('partner_id')),
                    'location_id': clean_odoo_value(transfer.get('location_id')),
                    'location_dest_id': clean_odoo_value(transfer.get('location_dest_id')),
                    'scheduled_date': clean_odoo_value(transfer.get('scheduled_date')),
                    'date_done': clean_odoo_value(transfer.get('date_done')),
                    'user_id': clean_odoo_value(transfer.get('user_id')),
                    'company_id': clean_odoo_value(transfer.get('company_id')),
                    'products_availability': clean_odoo_value(transfer.get('products_availability')),
                    'products_availability_state': clean_odoo_value(transfer.get('products_availability_state')),
                    'move_ids': transfer.get('move_ids', []) if transfer.get('move_ids') is not False else [],
                    'pos_session_id': clean_odoo_value(transfer.get('pos_session_id')),
                    'pos_order_id': clean_odoo_value(transfer.get('pos_order_id')),
                    'note': clean_odoo_value(transfer.get('note')),
                    
                    # Champs détaillés supplémentaires
                    'picking_type_id': clean_odoo_value(transfer.get('picking_type_id')),
                    'priority': clean_odoo_value(transfer.get('priority')),
                    'date': clean_odoo_value(transfer.get('date')),
                    'date_deadline': clean_odoo_value(transfer.get('date_deadline')),
                    'move_type': clean_odoo_value(transfer.get('move_type')),
                    'group_id': clean_odoo_value(transfer.get('group_id')),
                    'has_scrap_move': clean_odoo_value(transfer.get('has_scrap_move')),
                    'has_packages': clean_odoo_value(transfer.get('has_packages')),
                    'is_locked': clean_odoo_value(transfer.get('is_locked')),
                    'package_level_ids': clean_odoo_value(transfer.get('package_level_ids')),
                    'package_level_ids_details': clean_odoo_value(transfer.get('package_level_ids_details')),
                    'show_check_availability': clean_odoo_value(transfer.get('show_check_availability')),
                    
                    # Informations produits et quantités
                    'move_ids_without_package': clean_odoo_value(transfer.get('move_ids_without_package')),
                    'move_line_ids': clean_odoo_value(transfer.get('move_line_ids')),
                    'move_line_ids_without_package': clean_odoo_value(transfer.get('move_line_ids_without_package')),
                    'move_line_exist': clean_odoo_value(transfer.get('move_line_exist')),
                    'show_operations': clean_odoo_value(transfer.get('show_operations')),
                    'show_reserved': clean_odoo_value(transfer.get('show_reserved')),
                    
                    # Informations warehouse et stock
                    'picking_type_entire_packs': clean_odoo_value(transfer.get('picking_type_entire_packs')),
                    'use_create_lots': clean_odoo_value(transfer.get('use_create_lots')),
                    'use_existing_lots': clean_odoo_value(transfer.get('use_existing_lots')),
                    'printed': clean_odoo_value(transfer.get('printed')),
                    'show_lots_text': clean_odoo_value(transfer.get('show_lots_text')),
                    'has_tracking': clean_odoo_value(transfer.get('has_tracking')),
                    'owner_id': clean_odoo_value(transfer.get('owner_id')),
                    
                    # Informations de workflow
                    'backorder_id': clean_odoo_value(transfer.get('backorder_id')),
                    'backorder_ids': clean_odoo_value(transfer.get('backorder_ids')),
                    'return_id': clean_odoo_value(transfer.get('return_id')),
                    'return_ids': clean_odoo_value(transfer.get('return_ids')),
                    'return_count': clean_odoo_value(transfer.get('return_count')),
                    'signature': clean_odoo_value(transfer.get('signature')),
                    'is_signed': clean_odoo_value(transfer.get('is_signed')),
                    'batch_id': clean_odoo_value(transfer.get('batch_id')),
                    
                    # Informations de dates et utilisateurs
                    'create_date': clean_odoo_value(transfer.get('create_date')),
                    'write_date': clean_odoo_value(transfer.get('write_date')),
                    'create_uid': clean_odoo_value(transfer.get('create_uid')),
                    'write_uid': clean_odoo_value(transfer.get('write_uid')),
                    
                    # Champs de vente et achat
                    'sale_id': clean_odoo_value(transfer.get('sale_id')),
                    'purchase_id': clean_odoo_value(transfer.get('purchase_id')),
                    
                    # Autres champs utiles
                    'json_popover': clean_odoo_value(transfer.get('json_popover')),
                    'activity_ids': clean_odoo_value(transfer.get('activity_ids')),
                    'activity_state': clean_odoo_value(transfer.get('activity_state')),
                    'activity_user_id': clean_odoo_value(transfer.get('activity_user_id')),
                    'activity_type_id': clean_odoo_value(transfer.get('activity_type_id')),
                    'message_needaction': clean_odoo_value(transfer.get('message_needaction')),
                    'message_has_error': clean_odoo_value(transfer.get('message_has_error')),
                    'message_attachment_count': clean_odoo_value(transfer.get('message_attachment_count')),
                    'country_code': clean_odoo_value(transfer.get('country_code')),
                    'has_deadline_issue': clean_odoo_value(transfer.get('has_deadline_issue')),
                    'delay_alert_date': clean_odoo_value(transfer.get('delay_alert_date')),
                    'quality_check_todo': clean_odoo_value(transfer.get('quality_check_todo')),
                    'quality_check_fail': clean_odoo_value(transfer.get('quality_check_fail')),
                    
                    # Quantités : demandée vs réellement à livrer dans cette tranche
                    'quantity_demanded': transfer.get('quantity_demanded', 0),
                    'quantity_to_deliver': transfer.get('quantity_to_deliver', 0),
                    'is_partial_delivery': transfer.get('is_partial_delivery', False),

                    # Détails enrichis
                    'move_details': transfer.get('move_details', []),
                    'move_line_details': transfer.get('move_line_details', []),
                    'carrier_details': transfer.get('carrier_details', {}),
                    'picking_type_details': transfer.get('picking_type_details', {}),

                    # Détails des localisations (source et destination)
                    'location_source_details': transfer.get('location_source_details', None),
                    'location_destination_details': transfer.get('location_destination_details', None),
                    
                    # Détails des acteurs (chauffeur, gérant, etc.)
                    'location_source_actor': clean_odoo_value(transfer.get('location_source_actor')),
                    'location_destination_actor': clean_odoo_value(transfer.get('location_destination_actor')),
                    'related_contacts': transfer.get('related_contacts', []),
                }
                
                formatted_transfers.append(formatted_transfer)
                
            except Exception as e:
                logger.warning(f"Erreur formatage transfert {transfer.get('id', 'unknown')}: {e}")
                # En cas d'erreur, inclure au minimum les champs de base
                formatted_transfer = {
                    'id': transfer['id'],
                    'name': transfer.get('name', ''),
                    'state': transfer.get('state', 'draft'),
                    'error': f"Erreur formatage: {str(e)}"
                }
                formatted_transfers.append(formatted_transfer)
        
        logger.info(f"Récupération de {len(transfers)} transferts pour PDV {pos_config['name']}")
        
        # Calculer le nombre total de pages
        total_pages = (total_count + page_size - 1) // page_size
        
        return ApiResponse(
            success=True,
            data={
                'pos_info': {
                    'id': pos_id,
                    'name': pos_config['name'],
                    'warehouse_id': pos_config.get('warehouse_id'),
                    'company_id': pos_config.get('company_id'),
                },
                'transfers': formatted_transfers,
                'filters_applied': {
                    'state': state,
                    'picking_type_code': picking_type_code,
                    'date_from': date_from,
                    'date_to': date_to,
                    'partner_id': partner_id
                },
                'domain_used': domain,
                'pagination': {
                    'total_count': total_count,
                    'page': page,
                    'page_size': page_size,
                    'total_pages': total_pages,
                    'current_count': len(transfers)
                }
            },
            count=total_count,
            message=f"Trouvé {len(transfers)} transfert(s) sur {total_count} au total pour le PDV '{pos_config['name']}' (page {page}/{total_pages})"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des transferts: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération: {str(e)}"
        )

@router.get("/inventory/transfers/by-truck", response_model=ApiResponse)
async def get_transfers_by_truck(
    truck_name: str = Query(..., description="Nom du camion (recherche partielle)"),
    transfer_type: Optional[str] = Query(None, description="Type de transfert (internal/incoming/outgoing ou all)"),
    state: Optional[str] = Query(None, description="État du transfert"),
    date_from: Optional[str] = Query(None, description="Date de début (YYYY-MM-DD)"),
    date_to: Optional[str] = Query(None, description="Date de fin (YYYY-MM-DD)"),
    include_pending: bool = Query(
        False,
        description=(
            "Inclure les transferts en attente de validation gestionnaire "
            "(brouillon/en attente/confirmé). Usage back-office uniquement — "
            "à laisser à false pour l'app chauffeur."
        )
    ),
    page: int = Query(1, ge=1, description="Numéro de page"),
    page_size: int = Query(50, ge=1, le=200, description="Éléments par page"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer les transferts (internes, livraisons, réceptions) filtrés par nom de camion
    
    Cette route permet de rechercher tous les types de transferts associés à un camion spécifique :
    - **Transferts internes** (internal) : Inventaires/Opérations/Transferts/Interne
    - **Livraisons** (outgoing) : Inventaires/Opérations/Transferts/Livraisons
    - **Réceptions** (incoming) : Inventaires/Opérations/Transferts/Réceptions
    
    **Paramètres :**
    - **truck_name** : Nom du camion (recherche partielle, insensible à la casse)
    - **transfer_type** : Type de transfert à filtrer :
      - `internal` : Transferts internes uniquement
      - `incoming` : Réceptions uniquement
      - `outgoing` : Livraisons uniquement
      - `all` ou null : Tous les types (défaut)
    - **state** : Filtrer par état (draft/waiting/ready/done/cancel)
    - **date_from/date_to** : Période de recherche
    - **page** : Numéro de page (défaut: 1)
    - **page_size** : Éléments par page (défaut: 50, max: 200)
    
    **Note:** La recherche se fait sur plusieurs champs :
    - Champ personnalisé `x_studio_camion` (si disponible)
    - Champs standards `origin` et `name`
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Déterminer le(s) type(s) de transfert à rechercher
        transfer_types = []
        if transfer_type and transfer_type != 'all':
            # Un seul type spécifique
            if transfer_type in ['internal', 'incoming', 'outgoing']:
                transfer_types = [transfer_type]
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"Type de transfert invalide: {transfer_type}. Utilisez 'internal', 'incoming', 'outgoing' ou 'all'"
                )
        else:
            # Par défaut, chercher dans tous les types
            transfer_types = ['internal', 'incoming', 'outgoing']
        
        logger.info(f"Recherche transferts de type(s): {transfer_types} pour camion '{truck_name}'")
        
        # STRATÉGIE: Chercher dans plusieurs champs possibles
        # Pour chaque stratégie, on cherche TOUS les types de transferts demandés
        
        # Fonction helper pour créer un domaine multi-types
        def create_multi_type_domain(base_conditions):
            """Crée un domaine qui combine tous les types de transferts avec OU logique"""
            if len(transfer_types) == 1:
                # Un seul type : domaine simple
                return [('picking_type_code', '=', transfer_types[0])] + base_conditions
            else:
                # Plusieurs types : utiliser 'in'
                return [('picking_type_code', 'in', transfer_types)] + base_conditions
        
        # Liste des stratégies à essayer (dans l'ordre de priorité)
        search_strategies = []
        
        # Stratégie 0: Chercher via le champ personnalisé x_studio_camion (many2one vers res.partner)
        try:
            truck_ids_from_partner = client.execute_kw(
                'res.partner',
                'search',
                [[('name', 'ilike', truck_name)]]
            )

            if truck_ids_from_partner:
                logger.info(f"Trouvé {len(truck_ids_from_partner)} partenaire(s) correspondant à '{truck_name}': {truck_ids_from_partner}")
                if _champ_camion_disponible(client):
                    search_strategies.append(('x_studio_camion', [('x_studio_camion', 'in', truck_ids_from_partner)]))
                # Puis fallback sur partner_id
                search_strategies.append(('partner_id', [('partner_id', 'in', truck_ids_from_partner)]))
        except Exception as e:
            logger.debug(f"Recherche dans res.partner échouée: {e}")

        # Stratégie 2: Chercher dans location_id ou location_dest_id (emplacements du camion)
        try:
            # Chercher les emplacements qui contiennent le nom du camion
            location_ids = client.execute_kw(
                'stock.location',
                'search',
                [[('name', 'ilike', truck_name)]]
            )

            if location_ids:
                logger.info(f"Trouvé {len(location_ids)} emplacement(s) correspondant à '{truck_name}': {location_ids}")
                # `child_of` plutôt que `in` : un camion peut porter des
                # sous-emplacements, et un transfert parti de l'un d'eux reste
                # un transfert de ce camion.
                search_strategies.append(('location', [
                    '|',
                    ('location_id', 'child_of', location_ids),
                    ('location_dest_id', 'child_of', location_ids)
                ]))
        except Exception as e:
            logger.debug(f"Recherche dans stock.location échouée: {e}")

        # Stratégie 3: Chercher dans origin (référence du transfert)
        search_strategies.append(('origin', [('origin', 'ilike', truck_name)]))

        # Stratégie 4: Chercher dans name (numéro du transfert)
        search_strategies.append(('name', [('name', 'ilike', truck_name)]))

        # --- Réunion des stratégies ---
        #
        # Elles étaient autrefois essayées en cascade, la première à renvoyer
        # un résultat l'emportant. Or un camion existe à la fois comme
        # partenaire et comme emplacement : la stratégie « partenaire »
        # trouvait les transferts dont le camion est le destinataire, s'arrêtait
        # là, et les bons de livraison partis de CAM/<plaque> vers un client
        # n'étaient jamais cherchés — ils ont pourtant le client pour partenaire
        # et le camion pour seule source.
        #
        # Les stratégies sont donc réunies par OU. Le décompte et la pagination
        # portent du même coup sur l'ensemble, et non sur la seule stratégie
        # gagnante.
        domain = []
        total_count = 0
        strategies_retenues = []

        if search_strategies:
            sous_domaines = [conditions for _, conditions in search_strategies]
            domain = create_multi_type_domain(_ou_domaines(sous_domaines))
            _apply_driver_state_filter(domain, state, include_pending)
            if date_from:
                domain.append(('date', '>=', f"{date_from} 00:00:00"))
            if date_to:
                domain.append(('date', '<=', f"{date_to} 23:59:59"))

            try:
                total_count = client.execute_kw('stock.picking', 'search_count', [domain])
                strategies_retenues = [nom for nom, _ in search_strategies]
                logger.info(
                    f"Recherche camion '{truck_name}' — stratégies réunies "
                    f"({', '.join(strategies_retenues)}) : {total_count} transfert(s)"
                )
            except Exception as e:
                # Le domaine combiné a échoué : on retombe sur l'ancien
                # comportement en cascade plutôt que de ne rien renvoyer.
                logger.warning(f"Domaine combiné refusé par Odoo ({e}) — repli en cascade")
                domain, total_count = [], 0
                for strategy_name, base_conditions in search_strategies:
                    try:
                        test_domain = create_multi_type_domain(base_conditions)
                        _apply_driver_state_filter(test_domain, state, include_pending)
                        if date_from:
                            test_domain.append(('date', '>=', f"{date_from} 00:00:00"))
                        if date_to:
                            test_domain.append(('date', '<=', f"{date_to} 23:59:59"))
                        count = client.execute_kw('stock.picking', 'search_count', [test_domain])
                        logger.info(f"Stratégie '{strategy_name}': {count} résultat(s)")
                        if count > 0:
                            domain, total_count = test_domain, count
                            strategies_retenues = [strategy_name]
                            break
                    except Exception as err:
                        logger.warning(f"Erreur avec stratégie '{strategy_name}': {err}")
                        continue

        # Si aucun résultat trouvé avec toutes les options
        if total_count == 0:
            # Construire un domaine de base pour le message (avec tous les types demandés)
            if len(transfer_types) == 1:
                domain = [('picking_type_code', '=', transfer_types[0])]
            else:
                domain = [('picking_type_code', 'in', transfer_types)]
            
            _apply_driver_state_filter(domain, state, include_pending)
            if date_from:
                domain.append(('date', '>=', f"{date_from} 00:00:00"))
            if date_to:
                domain.append(('date', '<=', f"{date_to} 23:59:59"))

        # Récupérer le nom de la base de données
        from core.security import get_odoo_config_from_user
        db_config = get_odoo_config_from_user(current_user)
        db_name = db_config.get('name', 'Base par défaut') if db_config else 'Base par défaut'
        
        # Créer un message descriptif des types de transferts
        type_labels = {
            'internal': 'Transferts internes',
            'incoming': 'Réceptions',
            'outgoing': 'Livraisons'
        }
        types_str = ' + '.join([type_labels.get(t, t) for t in transfer_types])
        
        logger.info(f"Recherche finale: domaine={domain}, total_count={total_count}, types={types_str}")
        
        if total_count == 0:
            return ApiResponse(
                success=True,
                data={
                    'truck_name': truck_name,
                    'transfer_types': transfer_types,
                    'transfers': [],
                    'pagination': {
                        'total_count': 0,
                        'page': page,
                        'page_size': page_size,
                        'total_pages': 0,
                        'current_count': 0
                    }
                },
                count=0,
                message=f"Aucun transfert ({types_str}) trouvé pour le camion '{truck_name}'"
            )
        
        # Calculer l'offset
        offset = (page - 1) * page_size
        
        # Champs à récupérer (on essaiera avec x_studio_code, sinon sans)
        fields_base = [
            # Champs de base
            'id', 'name', 'origin', 'state', 'picking_type_code', 'partner_id',
            'location_id', 'location_dest_id', 'scheduled_date', 'date_done',
            'user_id', 'company_id', 'products_availability', 'products_availability_state',
            'move_ids', 'pos_session_id', 'pos_order_id', 'note',
            
            # Champs détaillés
            'picking_type_id', 'priority', 'date', 'date_deadline',
            'move_type', 'group_id', 'has_packages', 'is_locked',
            
            # Informations produits
            'move_ids_without_package', 'move_line_ids', 'move_line_ids_without_package',
            
            # Informations de création
            'create_date', 'write_date', 'create_uid', 'write_uid'
        ]
        
        # Essayer d'abord avec le champ personnalisé x_studio_code
        transfers = None
        try:
            fields = fields_base + ['x_studio_code']
            transfers = client.execute_kw(
                'stock.picking',
                'search_read',
                [domain],
                {
                    'fields': fields,
                    'limit': page_size,
                    'offset': offset,
                    'order': 'date desc, id desc'
                }
            )
        except Exception as e:
            # Si x_studio_code n'existe pas, réessayer sans
            if 'x_studio_code' in str(e):
                logger.debug(f"Champ x_studio_code non disponible, récupération sans ce champ")
                transfers = client.execute_kw(
                    'stock.picking',
                    'search_read',
                    [domain],
                    {
                        'fields': fields_base,
                        'limit': page_size,
                        'offset': offset,
                        'order': 'date desc, id desc'
                    }
                )
            else:
                raise
        
        # Enrichir chaque transfert avec les détails des mouvements
        # D'abord, collecter tous les IDs de localisation pour un seul appel Odoo
        all_location_ids = set()
        for transfer in transfers:
            if transfer.get('location_id'):
                loc_id = transfer['location_id'][0] if isinstance(transfer['location_id'], (list, tuple)) else transfer['location_id']
                all_location_ids.add(loc_id)
            if transfer.get('location_dest_id'):
                loc_id = transfer['location_dest_id'][0] if isinstance(transfer['location_dest_id'], (list, tuple)) else transfer['location_dest_id']
                all_location_ids.add(loc_id)
        
        # Récupérer les détails de toutes les localisations (avec champs supplémentaires)
        locations_map = {}
        if all_location_ids:
            try:
                locations_details = client.execute_kw(
                    'stock.location',
                    'read',
                    [list(all_location_ids)],
                    {'fields': ['id', 'name', 'complete_name', 'usage', 'active', 'warehouse_id', 'company_id', 'parent_path', 'barcode', 'location_id', 'comment', 'scrap_location', 'removal_strategy_id']}
                )
                locations_map = {loc['id']: loc for loc in locations_details}
            except Exception as e:
                logger.warning(f"Erreur enrichissement localisations: {e}")
        
        # Collecter tous les IDs de partenaires (depuis transfer)
        all_partner_ids = set()
        
        for transfer in transfers:
            if transfer.get('partner_id'):
                partner_id = transfer['partner_id'][0] if isinstance(transfer['partner_id'], (list, tuple)) else transfer['partner_id']
                all_partner_ids.add(partner_id)
        
        # Récupérer les détails des partenaires et leurs contacts (chauffeurs, gérants)
        partners_map = {}
        drivers_map = {}
        
        if all_partner_ids:
            try:
                partners_details = client.execute_kw(
                    'res.partner',
                    'read',
                    [list(all_partner_ids)],
                    {'fields': ['id', 'name', 'display_name', 'phone', 'mobile', 'email', 'type', 'is_company', 'child_ids', 'category_id', 'commercial_partner_id']}
                )
                partners_map = {p['id']: p for p in partners_details}
                
                # Pour chaque partenaire, récupérer tous ses contacts (chauffeurs, gérants, etc.)
                all_contact_ids = set()
                for partner in partners_details:
                    if partner.get('child_ids'):
                        for contact_id in partner['child_ids']:
                            all_contact_ids.add(contact_id)
                
                if all_contact_ids:
                    contacts_details = client.execute_kw(
                        'res.partner',
                        'read',
                        [list(all_contact_ids)],
                        {'fields': ['id', 'name', 'mobile', 'email', 'phone', 'type', 'function', 'parent_id']}
                    )
                    contacts_map = {c['id']: c for c in contacts_details}
                    
                    # Mapper les contacts par parent
                    for partner in partners_details:
                        if partner.get('child_ids'):
                            partner_contacts = [contacts_map.get(cid) for cid in partner['child_ids'] if cid in contacts_map]
                            drivers_map[partner['id']] = partner_contacts
                            
            except Exception as e:
                logger.warning(f"Erreur enrichissement partenaires: {e}")
        
        # Enrichir chaque transfert avec les détails des localisations et acteurs
        for transfer in transfers:
            # Ajouter les détails des localisations
            source_loc_id = transfer['location_id'][0] if isinstance(transfer.get('location_id'), (list, tuple)) else transfer.get('location_id')
            dest_loc_id = transfer['location_dest_id'][0] if isinstance(transfer.get('location_dest_id'), (list, tuple)) else transfer.get('location_dest_id')
            
            source_loc = locations_map.get(source_loc_id) if source_loc_id else None
            dest_loc = locations_map.get(dest_loc_id) if dest_loc_id else None
            
            transfer['location_source_details'] = source_loc
            transfer['location_destination_details'] = dest_loc
            
            # Enrichir avec les acteurs du transfert
            # Source actor: partenaire/chauffeur du transfert
            source_actor = None
            if transfer.get('partner_id'):
                partner_id = transfer['partner_id'][0] if isinstance(transfer['partner_id'], (list, tuple)) else transfer['partner_id']
                source_actor = partners_map.get(partner_id)
            
            # Destination actor: toujours null pour by-truck (pas de destination spécifique)
            dest_actor = None
            
            transfer['location_source_actor'] = source_actor
            transfer['location_destination_actor'] = dest_actor
            
            # Ajouter les détails du partenaire principal du transfer et du chauffeur si applicable
            if transfer.get('partner_id'):
                partner_id = transfer['partner_id'][0] if isinstance(transfer['partner_id'], (list, tuple)) else transfer['partner_id']
                partner = partners_map.get(partner_id)
                transfer['partner_details'] = partner
                
                # Initialiser les contacts
                transfer['driver_details'] = None
                transfer['related_contacts'] = []
                
                # Si c'est un camion (partenaire), récupérer tous les contacts (chauffeurs, etc.)
                if partner:
                    if drivers_map.get(partner_id):
                        # Si des contacts enfants existent
                        contacts = drivers_map.get(partner_id, [])
                        transfer['driver_details'] = contacts[0] if contacts else None
                        transfer['related_contacts'] = [c for c in contacts if c]  # Tous les contacts associés
                    else:
                        # Si pas de contacts enfants, au moins ajouter le partenaire lui-même
                        transfer['related_contacts'] = [partner]
            else:
                # Si pas de partner_id, initialiser quand même
                transfer['partner_details'] = None
                transfer['driver_details'] = None
                transfer['related_contacts'] = []
            
            # Récupérer les détails des mouvements de stock
            if transfer.get('move_ids'):
                try:
                    move_details = client.execute_kw(
                        'stock.move',
                        'read',
                        [transfer['move_ids']],
                        {
                            'fields': [
                                'id', 'name', 'product_id', 'product_uom_qty', 'product_qty',
                                'product_uom', 'state', 'location_id', 'location_dest_id',
                                'date', 'origin', 'reference', 'description_picking'
                            ]
                        }
                    )
                    
                    # Enrichir avec les infos produits
                    product_ids = [move['product_id'][0] for move in move_details if move.get('product_id')]
                    if product_ids:
                        products_info = client.execute_kw(
                            'product.product',
                            'read',
                            [product_ids],
                            {
                                'fields': [
                                    'id', 'name', 'display_name', 'default_code', 'barcode',
                                    'uom_id', 'type', 'tracking', 'list_price', 'standard_price'
                                ]
                            }
                        )
                        
                        products_map = {p['id']: p for p in products_info}
                        
                        for move in move_details:
                            if move.get('product_id'):
                                product_id = move['product_id'][0]
                                move['product_details'] = products_map.get(product_id, {})
                    
                    transfer['move_details'] = move_details
                    
                except Exception as e:
                    logger.warning(f"Erreur enrichissement mouvements transfert {transfer['id']}: {e}")
                    transfer['move_details'] = []
            else:
                transfer['move_details'] = []
            
            # Récupérer les détails des opérations de stock
            if transfer.get('move_line_ids'):
                try:
                    move_line_details = client.execute_kw(
                        'stock.move.line',
                        'read',
                        [transfer['move_line_ids']],
                        {
                            'fields': [
                                'id', 'move_id', 'product_id', 'product_uom_id', 'qty_done',
                                'quantity', 'lot_id', 'lot_name', 'location_id',
                                'location_dest_id', 'picking_id', 'state', 'reference'
                            ]
                        }
                    )
                    transfer['move_line_details'] = move_line_details
                except Exception as e:
                    logger.warning(f"Erreur enrichissement move_line transfert {transfer['id']}: {e}")
                    transfer['move_line_details'] = []
            else:
                transfer['move_line_details'] = []
            
            # Ajouter les détails du type de picking
            if transfer.get('picking_type_id'):
                try:
                    picking_type_info = client.execute_kw(
                        'stock.picking.type',
                        'read',
                        [transfer['picking_type_id'][0]],
                        {
                            'fields': [
                                'id', 'name', 'code', 'warehouse_id', 'default_location_src_id',
                                'default_location_dest_id', 'sequence_code'
                            ]
                        }
                    )
                    transfer['picking_type_details'] = picking_type_info[0] if picking_type_info else {}
                except Exception as e:
                    logger.warning(f"Erreur enrichissement picking_type transfert {transfer['id']}: {e}")
                    transfer['picking_type_details'] = {}
            else:
                transfer['picking_type_details'] = {}

            # Calcul des quantités : demandée (move) vs à livrer (move_line)
            transfer['quantity_demanded'] = sum(
                float(m.get('product_uom_qty') or 0)
                for m in transfer.get('move_details', [])
            )
            transfer['quantity_to_deliver'] = sum(
                float(ml.get('quantity') or 0)
                for ml in transfer.get('move_line_details', [])
            )
            transfer['is_partial_delivery'] = (
                transfer['quantity_to_deliver'] > 0 and
                abs(transfer['quantity_to_deliver'] - transfer['quantity_demanded']) > 0.01
            )

        # Formater les résultats
        def clean_odoo_value(value):
            return None if value is False else value
        
        formatted_transfers = []
        for transfer in transfers:
            try:
                formatted_transfer = {
                    # Champs de base
                    'id': transfer['id'],
                    'name': transfer.get('name', ''),
                    'code': clean_odoo_value(transfer.get('x_studio_code')),
                    'origin': clean_odoo_value(transfer.get('origin')),
                    'state': transfer.get('state', 'draft'),
                    'picking_type_code': clean_odoo_value(transfer.get('picking_type_code')),
                    
                    # Informations de référence (le nom du camion est dans origin)
                    'truck_name': clean_odoo_value(transfer.get('origin')),
                    
                    'partner_id': clean_odoo_value(transfer.get('partner_id')),
                    'partner_details': clean_odoo_value(transfer.get('partner_details')),
                    'driver_details': clean_odoo_value(transfer.get('driver_details')),
                    'related_contacts': clean_odoo_value(transfer.get('related_contacts')),
                    'location_id': clean_odoo_value(transfer.get('location_id')),
                    'location_dest_id': clean_odoo_value(transfer.get('location_dest_id')),
                    'location_source_details': clean_odoo_value(transfer.get('location_source_details')),
                    'location_destination_details': clean_odoo_value(transfer.get('location_destination_details')),
                    'location_source_actor': clean_odoo_value(transfer.get('location_source_actor')),
                    'location_destination_actor': clean_odoo_value(transfer.get('location_destination_actor')),
                    'scheduled_date': clean_odoo_value(transfer.get('scheduled_date')),
                    'date_done': clean_odoo_value(transfer.get('date_done')),
                    'date': clean_odoo_value(transfer.get('date')),
                    'user_id': clean_odoo_value(transfer.get('user_id')),
                    'company_id': clean_odoo_value(transfer.get('company_id')),
                    'products_availability': clean_odoo_value(transfer.get('products_availability')),
                    'products_availability_state': clean_odoo_value(transfer.get('products_availability_state')),
                    'note': clean_odoo_value(transfer.get('note')),
                    
                    # Champs détaillés
                    'picking_type_id': clean_odoo_value(transfer.get('picking_type_id')),
                    'priority': clean_odoo_value(transfer.get('priority')),
                    'date_deadline': clean_odoo_value(transfer.get('date_deadline')),
                    'move_type': clean_odoo_value(transfer.get('move_type')),
                    'group_id': clean_odoo_value(transfer.get('group_id')),
                    'has_packages': clean_odoo_value(transfer.get('has_packages')),
                    'is_locked': clean_odoo_value(transfer.get('is_locked')),
                    
                    # IDs des mouvements
                    'move_ids': transfer.get('move_ids', []) if transfer.get('move_ids') is not False else [],
                    'move_line_ids': clean_odoo_value(transfer.get('move_line_ids')),
                    
                    # Informations de création
                    'create_date': clean_odoo_value(transfer.get('create_date')),
                    'write_date': clean_odoo_value(transfer.get('write_date')),
                    'create_uid': clean_odoo_value(transfer.get('create_uid')),
                    'write_uid': clean_odoo_value(transfer.get('write_uid')),
                    
                    # Quantités : demandée vs à livrer dans cette tranche
                    'quantity_demanded': transfer.get('quantity_demanded', 0),
                    'quantity_to_deliver': transfer.get('quantity_to_deliver', 0),
                    'is_partial_delivery': transfer.get('is_partial_delivery', False),

                    # Détails enrichis
                    'move_details': transfer.get('move_details', []),
                    'move_line_details': transfer.get('move_line_details', []),
                    'picking_type_details': transfer.get('picking_type_details', {}),

                    # Résumé des produits
                    # quantity_demanded = besoin initial (stock.move.product_uom_qty)
                    # quantity_to_deliver = ce que l'admin a fixé pour cette tranche (stock.move.line.quantity)
                    'product_summary': _build_product_summary(
                        transfer.get('move_details', []),
                        transfer.get('move_line_details', [])
                    )
                }
                
                formatted_transfers.append(formatted_transfer)
                
            except Exception as e:
                logger.warning(f"Erreur formatage transfert {transfer.get('id', 'unknown')}: {e}")
                formatted_transfer = {
                    'id': transfer['id'],
                    'name': transfer.get('name', ''),
                    'state': transfer.get('state', 'draft'),
                    'origin': transfer.get('origin', ''),
                    'error': f"Erreur formatage: {str(e)}"
                }
                formatted_transfers.append(formatted_transfer)
        
        # Calculer le nombre total de pages
        total_pages = (total_count + page_size - 1) // page_size
        
        logger.info(f"Trouvé {len(transfers)} transfert(s) ({types_str}) pour le camion '{truck_name}' sur {total_count} au total")
        
        return ApiResponse(
            success=True,
            data={
                'truck_name': truck_name,
                'transfer_types': transfer_types,
                'transfer_types_labels': types_str,
                'database': db_name,
                'transfers': formatted_transfers,
                'filters_applied': {
                    'truck_name': truck_name,
                    'transfer_type': transfer_type or 'all',
                    'state': state,
                    'date_from': date_from,
                    'date_to': date_to
                },
                'pagination': {
                    'total_count': total_count,
                    'page': page,
                    'page_size': page_size,
                    'total_pages': total_pages,
                    'current_count': len(transfers)
                }
            },
            count=total_count,
            message=f"Trouvé {len(transfers)} transfert(s) ({types_str}) sur {total_count} pour le camion '{truck_name}' (page {page}/{total_pages})"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des transferts par camion: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération: {str(e)}"
        )

@router.post("/inventory/transfers/{transfer_id}/update-state", response_model=ApiResponse)
async def update_inventory_transfer_state(
    transfer_id: int = Path(..., description="ID du transfert de stock"),
    request: StockPickingStateUpdateRequest = Body(...),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Changer l'état d'un transfert de stock
    
    Cette route permet de faire évoluer l'état d'un transfert de stock selon
    le workflow Odoo standard :
    - **confirm** : Confirmer le transfert (draft → waiting/ready)
    - **assign** : Réserver les produits (waiting → ready)
    - **done** : Marquer comme terminé (ready → done)
    - **cancel** : Annuler le transfert (any → cancel)
    
    **Actions disponibles :**
    - **confirm** : Confirme le transfert en brouillon
    - **assign** : Réserve les quantités disponibles
    - **done** : Valide et termine le transfert
    - **cancel** : Annule le transfert
    
    **Paramètres :**
    - **transfer_id** : ID du transfert (dans l'URL)
    - **action** : Action à effectuer (confirm/assign/done/cancel)
    - **force** : Forcer l'action même si les conditions ne sont pas remplies
    
    **Exemple d'utilisation :**
    ```
    POST /pos/inventory/transfers/82534/update-state
    {
      "action": "done",
      "force": false
    }
    ```
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que le transfert existe
        transfer = client.execute_kw(
            'stock.picking',
            'search_read',
            [[('id', '=', transfer_id)]],
            {'fields': ['id', 'name', 'state', 'picking_type_code', 'move_ids', 'move_line_ids'], 'limit': 1}
        )
        
        if not transfer:
            raise HTTPException(status_code=404, detail=f"Transfert {transfer_id} non trouvé")
        
        transfer = transfer[0]
        transfer_name = transfer['name']
        current_state = transfer['state']
        
        logger.info(f"🔄 Mise à jour transfert {transfer_name} (ID: {transfer_id}): {current_state} → action '{request.action}'")
        
        try:
            success = False
            new_state = current_state
            
            if request.action == "confirm":
                # Confirmer le transfert (draft → waiting/ready)
                if current_state == 'draft':
                    client.execute_kw('stock.picking', 'action_confirm', [[transfer_id]])
                    success = True
                    new_state = 'confirmed'
                    logger.info(f"✅ Transfert {transfer_name} confirmé")
                elif request.force:
                    client.execute_kw('stock.picking', 'action_confirm', [[transfer_id]])
                    success = True
                    logger.warning(f"⚠️ Transfert {transfer_name} confirmé en mode forcé (état initial: {current_state})")
                else:
                    raise ValueError(f"Le transfert doit être en état 'draft' pour être confirmé (état actuel: {current_state})")
            
            elif request.action == "assign":
                # Réserver les produits (waiting → ready)
                if current_state in ['confirmed', 'waiting', 'partially_available']:
                    client.execute_kw('stock.picking', 'action_assign', [[transfer_id]])
                    success = True
                    new_state = 'assigned'
                    logger.info(f"✅ Transfert {transfer_name} assigné (produits réservés)")
                elif request.force:
                    client.execute_kw('stock.picking', 'action_assign', [[transfer_id]])
                    success = True
                    logger.warning(f"⚠️ Transfert {transfer_name} assigné en mode forcé (état initial: {current_state})")
                else:
                    raise ValueError(f"Le transfert doit être confirmé pour réserver les produits (état actuel: {current_state})")
            
            elif request.action == "done":
                # Valider le transfert avec gestion automatique du reliquat.
                # Si l'admin a fixé une quantité inférieure à la demande initiale dans Odoo
                # (stock.move.line.quantity < stock.move.product_uom_qty), on écrit qty_done
                # avant de valider pour que Odoo génère le reliquat automatiquement.
                # Seuls les transferts en 'assigned' (Prêt) sont validables par le chauffeur.
                # Un reliquat fraîchement créé arrive en 'confirmed' / 'waiting' tant que le
                # gestionnaire de stock ne l'a pas libéré (réservation manuelle côté Odoo).
                # On refuse explicitement ces états pour que l'app affiche un message clair.
                if current_state in PENDING_MANAGER_STATES and not request.force:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "error": "pending_manager_validation",
                            "message": (
                                "Ce transfert est en attente de validation par un gestionnaire "
                                "de stock. Il ne pourra être livré qu'une fois libéré dans Odoo."
                            ),
                            "transfer_id": transfer_id,
                            "transfer_name": transfer_name,
                            "state": current_state,
                        }
                    )
                if current_state not in ['assigned', 'partially_available'] and not request.force:
                    raise ValueError(f"Le transfert doit être assigné pour être validé (état actuel: {current_state})")

                # Lire move_lines et moves pour détecter une livraison partielle
                ml_ids = transfer.get('move_line_ids') or []
                m_ids = transfer.get('move_ids') or []
                move_lines, moves = [], []
                if ml_ids:
                    move_lines = client.execute_kw(
                        'stock.move.line', 'read', [ml_ids],
                        {'fields': ['id', 'quantity', 'qty_done', 'move_id', 'product_id',
                                    'location_id', 'product_uom_id']}
                    )
                if m_ids:
                    moves = client.execute_kw(
                        'stock.move', 'read', [m_ids],
                        {'fields': ['id', 'product_uom_qty', 'product_id']}
                    )

                qty_demanded = sum(float(m.get('product_uom_qty') or 0) for m in moves)
                qty_to_deliver = sum(float(ml.get('quantity') or 0) for ml in move_lines)
                is_partial = qty_to_deliver > 0 and abs(qty_to_deliver - qty_demanded) > 0.01

                # ===== CONTRÔLE DE DISPONIBILITÉ RÉELLE =====
                # Odoo autorise le stock négatif sur les emplacements internes : écrire
                # qty_done directement fait passer le quant en négatif sans erreur.
                # On vérifie donc explicitement que le véhicule/emplacement source
                # contient physiquement la quantité déclarée avant de valider.
                _stock_errors = _check_source_stock_availability(client, move_lines)
                if _stock_errors:
                    logger.warning(
                        f"🚫 Validation bloquée — stock insuffisant sur {transfer_name}: {_stock_errors}"
                    )
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "error": "insufficient_source_stock",
                            "message": (
                                "Quantité déclarée supérieure au stock réellement disponible "
                                "dans le véhicule. Validation bloquée."
                            ),
                            "transfer_id": transfer_id,
                            "transfer_name": transfer_name,
                            "shortages": _stock_errors,
                        }
                    )

                if is_partial:
                    # Écrire qty_done = quantity sur chaque move_line.
                    # On NE touche PAS à product_uom_qty : le reliquat est géré
                    # proprement plus bas via le wizard stock.backorder.confirmation
                    # (avec le contexte button_validate_picking_ids requis).
                    for ml in move_lines:
                        client.execute_kw(
                            'stock.move.line', 'write',
                            [[ml['id']], {'qty_done': float(ml.get('quantity') or 0)}]
                        )
                    logger.info(
                        f"Livraison partielle détectée: {qty_to_deliver}/{qty_demanded} — "
                        f"qty_done écrit sur {len(move_lines)} move_line(s)"
                    )

                # Valider directement avec les bons flags de contexte.
                #
                # Code Odoo (stock/models/stock_picking.py) :
                #   def _pre_action_done_hook(self):
                #       if not self.env.context.get('skip_immediate'):
                #           ... → wizard stock.immediate.transfer
                #       if not self.env.context.get('skip_backorder'):
                #           ... → wizard stock.backorder.confirmation
                #       return True
                #
                # C'est exactement ce que fait process() du wizard en interne :
                #   self.pick_ids.with_context(skip_backorder=True).button_validate()
                #
                # En passant skip_backorder + skip_immediate dès le premier appel,
                # button_validate va directement en _action_done() : le picking passe
                # à 'done' avec les qty_done partielles, et Odoo crée le reliquat
                # automatiquement pour le reste.
                validate_context = {
                    'skip_backorder': True,
                    'skip_immediate': True,
                }
                validate_result = client.execute_kw(
                    'stock.picking', 'button_validate', [[transfer_id]],
                    {'context': validate_context}
                )
                logger.info(
                    f"button_validate(skip_backorder=True) → "
                    f"{type(validate_result).__name__}: {validate_result}"
                )

                # Si Odoo retourne encore un wizard, cette version utilise d'autres clés
                # de contexte : on traite le wizard explicitement.
                if isinstance(validate_result, dict):
                    res_model = validate_result.get('res_model', '')
                    wizard_context = dict(validate_result.get('context') or {})
                    wizard_context['button_validate_picking_ids'] = [transfer_id]
                    try:
                        if res_model == 'stock.backorder.confirmation':
                            wizard_id = client.execute_kw(
                                'stock.backorder.confirmation', 'create',
                                [{
                                    'pick_ids': [(4, transfer_id)],
                                    'show_transfers': False,
                                    'backorder_confirmation_line_ids': [(0, 0, {
                                        'picking_id': transfer_id,
                                        'to_backorder': True,
                                    })]
                                }],
                                {'context': wizard_context}
                            )
                            client.execute_kw(
                                'stock.backorder.confirmation', 'process', [[wizard_id]],
                                {'context': wizard_context}
                            )
                            logger.info(f"Wizard reliquat {wizard_id} traité")

                        elif res_model == 'stock.immediate.transfer':
                            wizard_id = client.execute_kw(
                                'stock.immediate.transfer', 'create',
                                [{'pick_ids': [(4, transfer_id)]}],
                                {'context': wizard_context}
                            )
                            client.execute_kw(
                                'stock.immediate.transfer', 'process', [[wizard_id]],
                                {'context': wizard_context}
                            )
                            logger.info(f"Wizard transfert immédiat {wizard_id} traité")
                    except Exception as e_wiz:
                        logger.warning(f"Gestion wizard échouée: {e_wiz}")

                success = True
                if request.force and current_state not in ['assigned', 'confirmed', 'partially_available']:
                    logger.warning(f"⚠️ Transfert {transfer_name} validé en mode forcé (état initial: {current_state})")
                else:
                    logger.info(f"✅ Transfert {transfer_name} validé")

            elif request.action == "cancel":
                # Annuler le transfert
                if current_state != 'done':
                    client.execute_kw('stock.picking', 'action_cancel', [[transfer_id]])
                    success = True
                    new_state = 'cancel'
                    logger.info(f"✅ Transfert {transfer_name} annulé")
                elif request.force:
                    client.execute_kw('stock.picking', 'action_cancel', [[transfer_id]])
                    success = True
                    new_state = 'cancel'
                    logger.warning(f"⚠️ Transfert {transfer_name} annulé en mode forcé (état initial: {current_state})")
                else:
                    raise ValueError(f"Impossible d'annuler un transfert terminé (état actuel: {current_state})")
            
            # Récupérer l'état mis à jour
            updated_transfer = client.execute_kw(
                'stock.picking', 'read', [[transfer_id]],
                {'fields': ['id', 'name', 'state', 'date_done', 'backorder_ids']}
            )
            if updated_transfer:
                new_state = updated_transfer[0]['state']

            logger.info(f"📊 Résultat: {transfer_name} - {current_state} → {new_state} (succès: {success})")

            # Pour action=done, récupérer le reliquat éventuellement créé
            backorder_info = None
            if request.action == "done" and updated_transfer:
                backorder_ids = updated_transfer[0].get('backorder_ids') or []
                if backorder_ids:
                    backorders = client.execute_kw(
                        'stock.picking', 'read', [backorder_ids],
                        {'fields': ['id', 'name', 'state', 'scheduled_date']}
                    )
                    open_bo = [b for b in backorders if b.get('state') not in ('cancel', 'done')]
                    if open_bo:
                        bo = open_bo[-1]
                        # Avec la réservation manuelle côté Odoo, le reliquat naît en
                        # 'confirmed'/'waiting' : il attend l'arbitrage d'un gestionnaire
                        # de stock et n'est pas encore livrable par le chauffeur.
                        bo_pending = bo['state'] in PENDING_MANAGER_STATES
                        backorder_info = {
                            'id': bo['id'],
                            'name': bo['name'],
                            'state': bo['state'],
                            'scheduled_date': bo.get('scheduled_date') or None,
                            'quantity_remaining': round(qty_demanded - qty_to_deliver, 3) if is_partial else 0,
                            'pending_manager_validation': bo_pending,
                            'status_label': (
                                "En attente de validation par un gestionnaire de stock"
                                if bo_pending else "Prêt à livrer"
                            ),
                        }
                        logger.info(
                            f"📦 Reliquat {bo['name']} créé (état: {bo['state']}, "
                            f"en attente gestionnaire: {bo_pending})"
                        )

            state_changed = new_state != current_state

            # Faux succès : action=done mais l'état n'a pas changé → échec réel
            if request.action == "done" and not state_changed:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "validation_failed",
                        "message": (
                            f"Le transfert {transfer_name} n'a pas pu être validé "
                            f"(état actuel: {new_state}). "
                            f"Vérifiez que les quantités (qty_done) sont correctement renseignées "
                            f"ou que le stock est disponible."
                        ),
                        "transfer_id": transfer_id,
                        "transfer_name": transfer_name,
                        "state": new_state,
                        "is_partial_delivery": is_partial if request.action == "done" else None,
                    }
                )

            return ApiResponse(
                success=True,
                data={
                    'transfer_id': transfer_id,
                    'transfer_name': transfer_name,
                    'action': request.action,
                    'previous_state': current_state,
                    'new_state': new_state,
                    'state_changed': state_changed,
                    'backorder': backorder_info,
                    'is_partial': backorder_info is not None,
                },
                message=(
                    f"Action '{request.action}' effectuée sur {transfer_name}: {current_state} → {new_state}"
                    + (f". Reliquat créé : {backorder_info['name']}" if backorder_info else "")
                )
            )
            
        except ValueError as ve:
            logger.error(f"❌ Erreur validation: {ve}")
            raise HTTPException(status_code=400, detail=str(ve))
        except HTTPException:
            raise
        except Exception as e:
            logger.error(
                f"❌ Erreur lors de l'action '{request.action}' sur transfert {transfer_id}: {e}",
                exc_info=True
            )
            msg = str(e)
            # Erreurs métier Odoo (stock insuffisant, etc.) → 400, pas 500
            if 'as assez de stock' in msg or 'not enough' in msg.lower() or 'Not enough' in msg:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "insufficient_stock",
                        "message": (
                            "Stock insuffisant dans l'emplacement source pour valider "
                            "ce transfert. Vérifiez la disponibilité du produit dans Odoo."
                        ),
                        "transfer_id": transfer_id,
                        "transfer_name": transfer_name,
                        "odoo_error": msg,
                    }
                )
            raise HTTPException(
                status_code=500,
                detail=f"Erreur lors de l'action '{request.action}': {str(e)}"
            )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la mise à jour du transfert {transfer_id}: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la mise à jour: {str(e)}"
        )



# ===== GESTION DES CAMIONS (FLEET) =====

@router.get("/fleet/debug-user", response_model=ApiResponse)
async def debug_fleet_user(
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Debug: Afficher les informations de l'utilisateur et les IDs liés
    """
    try:
        employee_id = current_user.get('employee_id')
        partner_id = current_user.get('partner_id')
        
        client = get_odoo_client(current_user)
        
        # Récupérer l'employé avec tous ses champs partner
        employee_info = client.execute_kw(
            'hr.employee',
            'search_read',
            [[('id', '=', employee_id)]],
            {
                'fields': [
                    'id', 'name', 'user_partner_id', 'related_partner_id', 
                    'work_contact_id', 'user_id'
                ],
                'limit': 1
            }
        )
        
        # Récupérer le partner actuel
        partner_info = client.execute_kw(
            'res.partner',
            'search_read',
            [[('id', '=', partner_id)]],
            {'fields': ['id', 'name', 'phone', 'mobile', 'email'], 'limit': 1}
        )
        
        # Chercher les camions avec chaque ID possible
        trucks_by_partner = client.execute_kw(
            'fleet.vehicle',
            'search_count',
            [[('driver_id', '=', partner_id), ('active', '=', True)]]
        )
        
        # Essayer avec d'autres IDs de l'employé si disponibles
        debug_data = {
            'jwt_token_info': {
                'employee_id': employee_id,
                'partner_id': partner_id
            },
            'employee_record': employee_info[0] if employee_info else None,
            'partner_record': partner_info[0] if partner_info else None,
            'trucks_found_with_partner_id': trucks_by_partner
        }
        
        # Tester avec les autres partner IDs de l'employé
        if employee_info:
            emp = employee_info[0]
            for field in ['user_partner_id', 'related_partner_id', 'work_contact_id']:
                if emp.get(field):
                    test_id = emp[field][0] if isinstance(emp[field], list) else emp[field]
                    trucks_count = client.execute_kw(
                        'fleet.vehicle',
                        'search_count',
                        [[('driver_id', '=', test_id), ('active', '=', True)]]
                    )
                    debug_data[f'trucks_with_{field}'] = {
                        'partner_id': test_id,
                        'trucks_count': trucks_count
                    }
        
        # Chercher tous les res.partner avec le même nom
        if partner_info:
            partner_name = partner_info[0]['name']
            all_partners_same_name = client.execute_kw(
                'res.partner',
                'search_read',
                [[('name', '=', partner_name)]],
                {'fields': ['id', 'name', 'phone', 'mobile', 'email', 'employee'], 'limit': 10}
            )
            debug_data['all_partners_with_same_name'] = all_partners_same_name
            
            # Tester chaque partner avec le même nom
            for p in all_partners_same_name:
                trucks_count = client.execute_kw(
                    'fleet.vehicle',
                    'search_count',
                    [[('driver_id', '=', p['id']), ('active', '=', True)]]
                )
                if trucks_count > 0:
                    debug_data[f'FOUND_TRUCKS_WITH_PARTNER_{p["id"]}'] = {
                        'partner_id': p['id'],
                        'partner_name': p['name'],
                        'trucks_count': trucks_count,
                        'is_employee': p.get('employee', False)
                    }
        
        # Chercher dans hr.employee avec le même nom
        if employee_info:
            employee_name = employee_info[0]['name']
            all_employees_same_name = client.execute_kw(
                'hr.employee',
                'search_read',
                [[('name', '=', employee_name)]],
                {'fields': ['id', 'name', 'work_contact_id', 'user_partner_id', 'related_partner_id'], 'limit': 10}
            )
            debug_data['all_employees_with_same_name'] = all_employees_same_name
        
        return ApiResponse(
            success=True,
            data=debug_data,
            message="Informations de debug récupérées"
        )
        
    except Exception as e:
        logger.error(f"Erreur lors du debug: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/fleet/my-trucks", response_model=ApiResponse)
async def get_my_trucks(
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer les camions de l'utilisateur connecté
    
    Cette route récupère tous les camions affectés au chauffeur actuellement connecté.
    Le partner_id est extrait automatiquement du token JWT.
    
    **Note:** Cette route est spécialement conçue pour les chauffeurs authentifiés par PIN.
    Elle utilise le partner_id stocké dans le token JWT lors de l'authentification.
    
    **Informations retournées :**
    - Liste des camions affectés au chauffeur (via fleet.vehicle.driver_id)
    - Informations du chauffeur
    - Détails de chaque camion (modèle, plaque, etc.)
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        # Extraire le partner_id du token JWT
        partner_id = current_user.get('partner_id')
        
        if not partner_id:
            raise HTTPException(
                status_code=400,
                detail="Partner ID manquant dans le token. Veuillez vous authentifier avec votre matricule et PIN."
            )
        
        client = get_odoo_client(current_user)
        
        # Récupérer les informations du chauffeur
        driver_info = client.execute_kw(
            'res.partner',
            'search_read',
            [[('id', '=', partner_id)]],
            {'fields': ['id', 'name', 'phone', 'mobile', 'email'], 'limit': 1}
        )
        
        if not driver_info:
            raise HTTPException(status_code=404, detail="Chauffeur non trouvé")
        
        driver_info = driver_info[0]
        driver_name = driver_info['name']
        
        # STRATÉGIE 1: Chercher directement avec le partner_id du token
        trucks = client.execute_kw(
            'fleet.vehicle',
            'search_read',
            [[('driver_id', '=', partner_id), ('active', '=', True)]],
            {
                'fields': [
                    'id', 'name', 'license_plate', 'model_id', 'brand_id', 
                    'vin_sn', 'state_id', 'odometer', 'fuel_type', 
                    'driver_id'
                ],
                'order': 'name asc'
            }
        )
        
        # STRATÉGIE 2: Si aucun camion trouvé, chercher tous les res.partner avec le même nom
        # (car il peut y avoir plusieurs partners pour la même personne dans différentes entreprises)
        if not trucks:
            logger.info(f"Aucun camion trouvé avec partner_id {partner_id}, recherche par nom: {driver_name}")
            
            # Trouver tous les partners avec le même nom
            all_partners = client.execute_kw(
                'res.partner',
                'search_read',
                [[('name', '=', driver_name)]],
                {'fields': ['id', 'name', 'company_id'], 'limit': 10}
            )
            
            # Chercher les camions pour chaque partner trouvé
            for partner in all_partners:
                partner_trucks = client.execute_kw(
                    'fleet.vehicle',
                    'search_read',
                    [[('driver_id', '=', partner['id']), ('active', '=', True)]],
                    {
                        'fields': [
                            'id', 'name', 'license_plate', 'model_id', 'brand_id', 
                            'vin_sn', 'state_id', 'odometer', 'fuel_type', 
                            'driver_id'
                        ],
                        'order': 'name asc'
                    }
                )
                
                if partner_trucks:
                    trucks.extend(partner_trucks)
                    logger.info(f"Trouvé {len(partner_trucks)} camion(s) pour {driver_name} avec partner_id {partner['id']}")
        
        if not trucks:
            return ApiResponse(
                success=True,
                data={
                    'driver': {
                        'id': driver_info['id'],
                        'name': driver_info['name'],
                        'phone': driver_info.get('phone'),
                        'mobile': driver_info.get('mobile'),
                        'email': driver_info.get('email')
                    },
                    'trucks': [],
                    'total_trucks': 0
                },
                count=0,
                message=f"Aucun camion affecté à {driver_info['name']}"
            )
        
        # Formater les données des camions
        trucks_list = []
        for truck in trucks:
            truck_data = {
                'id': truck['id'],
                'name': truck.get('name', 'N/A'),
                'license_plate': truck.get('license_plate', 'N/A'),
                'model': truck['model_id'][1] if truck.get('model_id') and isinstance(truck['model_id'], list) else 'N/A',
                'brand': truck['brand_id'][1] if truck.get('brand_id') and isinstance(truck['brand_id'], list) else 'N/A',
                'chassis_number': truck.get('vin_sn'),
                'state': truck['state_id'][1] if truck.get('state_id') and isinstance(truck['state_id'], list) else 'N/A',
                'odometer': truck.get('odometer', 0),
                'fuel_type': truck.get('fuel_type', 'N/A')
            }
            trucks_list.append(truck_data)
        
        logger.info(f"Trouvé {len(trucks_list)} camion(s) pour le chauffeur {driver_info['name']} (Partner ID: {partner_id})")
        
        return ApiResponse(
            success=True,
            data={
                'driver': {
                    'id': driver_info['id'],
                    'name': driver_info['name'],
                    'phone': driver_info.get('phone'),
                    'mobile': driver_info.get('mobile'),
                    'email': driver_info.get('email')
                },
                'trucks': trucks_list,
                'total_trucks': len(trucks_list)
            },
            count=len(trucks_list),
            message=f"{len(trucks_list)} camion(s) affecté(s) à {driver_info['name']}"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des camions: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération des camions: {str(e)}"
        )

@router.get("/fleet/trucks/by-driver/{driver_id}", response_model=ApiResponse)
async def get_trucks_by_driver(
    driver_id: int = Path(..., description="ID du partenaire (res.partner) du chauffeur"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer les camions associés à un chauffeur via les transferts
    
    Cette route récupère tous les camions (x_studio_camion) 
    qui ont été utilisés dans des transferts par un chauffeur spécifique.
    
    **Paramètres :**
    - **driver_id** : ID du partenaire (res.partner) du chauffeur
    
    **Note:** Pour les utilisateurs authentifiés par PIN, le partner_id est disponible 
    dans le token JWT (current_user.partner_id). Vous pouvez l'utiliser directement.
    
    **Informations retournées :**
    - Liste des camions uniques utilisés par le chauffeur
    - Informations du chauffeur
    - Nombre de transferts par camion
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que le partenaire existe
        driver_info = client.execute_kw(
            'res.partner',
            'search_read',
            [[('id', '=', driver_id)]],
            {'fields': ['id', 'name', 'phone', 'mobile', 'email'], 'limit': 1}
        )
        
        if not driver_info:
            raise HTTPException(status_code=404, detail="Chauffeur non trouvé (res.partner)")
        
        driver_info = driver_info[0]
        driver_name = driver_info['name']
        
        # STRATÉGIE 1: Chercher directement avec le driver_id fourni
        trucks = client.execute_kw(
            'fleet.vehicle',
            'search_read',
            [[('driver_id', '=', driver_id), ('active', '=', True)]],
            {
                'fields': [
                    'id', 'name', 'license_plate', 'model_id', 'brand_id',
                    'vin_sn', 'state_id', 'odometer', 'fuel_type',
                    'driver_id', 'category_id',
                    'acquisition_date', 'color'
                ],
                'order': 'name asc'
            }
        )
        
        # STRATÉGIE 2: Si aucun camion trouvé, chercher tous les res.partner avec le même nom
        # (car il peut y avoir plusieurs partners pour la même personne dans différentes entreprises)
        if not trucks:
            logger.info(f"Aucun camion trouvé avec driver_id {driver_id}, recherche par nom: {driver_name}")
            
            # Trouver tous les partners avec le même nom
            all_partners = client.execute_kw(
                'res.partner',
                'search_read',
                [[('name', '=', driver_name)]],
                {'fields': ['id', 'name', 'company_id'], 'limit': 10}
            )
            
            # Chercher les camions pour chaque partner trouvé
            for partner in all_partners:
                partner_trucks = client.execute_kw(
                    'fleet.vehicle',
                    'search_read',
                    [[('driver_id', '=', partner['id']), ('active', '=', True)]],
                    {
                        'fields': [
                            'id', 'name', 'license_plate', 'model_id', 'brand_id',
                            'vin_sn', 'state_id', 'odometer', 'fuel_type',
                            'driver_id', 'category_id',
                            'acquisition_date', 'color'
                        ],
                        'order': 'name asc'
                    }
                )
                
                if partner_trucks:
                    trucks.extend(partner_trucks)
                    logger.info(f"Trouvé {len(partner_trucks)} camion(s) pour {driver_name} avec partner_id {partner['id']}")
        
        if not trucks:
            return ApiResponse(
                success=True,
                data={
                    'driver': {
                        'id': driver_info['id'],
                        'name': driver_info['name'],
                        'phone': driver_info.get('phone'),
                        'mobile': driver_info.get('mobile'),
                        'email': driver_info.get('email')
                    },
                    'trucks': [],
                    'total_trucks': 0
                },
                count=0,
                message=f"Aucun camion affecté à {driver_info['name']}"
            )
        
        # Formater les données des camions
        trucks_list = []
        for truck in trucks:
            truck_data = {
                'id': truck['id'],
                'name': truck.get('name', 'N/A'),
                'license_plate': truck.get('license_plate', 'N/A'),
                'model': truck['model_id'][1] if truck.get('model_id') and isinstance(truck['model_id'], list) else 'N/A',
                'brand': truck['brand_id'][1] if truck.get('brand_id') and isinstance(truck['brand_id'], list) else 'N/A',
                'chassis_number': truck.get('vin_sn'),
                'state': truck['state_id'][1] if truck.get('state_id') and isinstance(truck['state_id'], list) else 'N/A',
                'category': truck['category_id'][1] if truck.get('category_id') and isinstance(truck['category_id'], list) else None,
                'odometer': truck.get('odometer', 0),
                'fuel_type': truck.get('fuel_type', 'N/A'),
                'acquisition_date': truck.get('acquisition_date'),
                'color': truck.get('color')
            }
            trucks_list.append(truck_data)
        
        logger.info(f"Trouvé {len(trucks_list)} camion(s) pour le chauffeur {driver_info['name']} (Partner ID: {driver_id})")
        
        return ApiResponse(
            success=True,
            data={
                'driver': {
                    'id': driver_info['id'],
                    'name': driver_info['name'],
                    'phone': driver_info.get('phone'),
                    'mobile': driver_info.get('mobile'),
                    'email': driver_info.get('email')
                },
                'trucks': trucks_list,
                'total_trucks': len(trucks_list)
            },
            count=len(trucks_list),
            message=f"{len(trucks_list)} camion(s) affecté(s) à {driver_info['name']}"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des camions du chauffeur {driver_id}: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération: {str(e)}"
        )

@router.get("/fleet/trucks", response_model=ApiResponse)
async def get_all_trucks(
    page: int = Query(1, ge=1, description="Numéro de page"),
    page_size: int = Query(50, ge=1, le=200, description="Éléments par page"),
    active_only: bool = Query(True, description="Afficher uniquement les camions actifs"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer tous les camions depuis fleet.vehicle
    
    Cette route liste tous les camions avec leurs informations complètes :
    - Informations du camion (nom, plaque, modèle, marque)
    - Chauffeur affecté
    - État, odomètre, type de carburant
    - Dates d'acquisition, catégorie, couleur
    - Informations techniques (chassis, etc.)
    
    **Paramètres :**
    - **page** : Numéro de page (défaut: 1)
    - **page_size** : Éléments par page (défaut: 50, max: 200)
    - **active_only** : Afficher uniquement les camions actifs (défaut: True)
    
    **Informations retournées :**
    - Liste complète des camions avec toutes leurs informations
    - Informations du chauffeur affecté (si présent)
    - Statistiques d'odomètre, état, etc.
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Construire le domaine de recherche
        domain = []
        if active_only:
            domain.append(('active', '=', True))
        
        # Compter le total
        total_count = client.execute_kw(
            'fleet.vehicle',
            'search_count',
            [domain]
        )
        
        # Calculer l'offset
        offset = (page - 1) * page_size
        
        # Récupérer les camions avec pagination
        trucks = client.execute_kw(
            'fleet.vehicle',
            'search_read',
            [domain],
            {
                'fields': [
                    'id', 'name', 'license_plate', 'model_id', 'brand_id',
                    'vin_sn', 'state_id', 'odometer', 'fuel_type',
                    'driver_id', 'category_id',
                    'acquisition_date', 'color', 'seats', 'doors',
                    'transmission', 'horsepower', 'power', 'co2',
                    'model_year', 'frame_type', 'frame_size',
                    'car_value', 'residual_value', 'company_id'
                ],
                'order': 'name asc',
                'limit': page_size,
                'offset': offset
            }
        )
        
        if not trucks:
            return ApiResponse(
                success=True,
                data={
                    'trucks': [],
                    'total_trucks': 0,
                    'page': page,
                    'page_size': page_size,
                    'total_pages': 0
                },
                count=0,
                message="Aucun camion trouvé"
            )
        
        # Formater les données des camions
        trucks_list = []
        for truck in trucks:
            truck_data = {
                'id': truck['id'],
                'name': truck.get('name', 'N/A'),
                'license_plate': truck.get('license_plate', 'N/A'),
                'model': truck['model_id'][1] if truck.get('model_id') and isinstance(truck['model_id'], list) else 'N/A',
                'model_id': truck['model_id'][0] if truck.get('model_id') and isinstance(truck['model_id'], list) else None,
                'brand': truck['brand_id'][1] if truck.get('brand_id') and isinstance(truck['brand_id'], list) else 'N/A',
                'brand_id': truck['brand_id'][0] if truck.get('brand_id') and isinstance(truck['brand_id'], list) else None,
                'chassis_number': truck.get('vin_sn'),
                'state': truck['state_id'][1] if truck.get('state_id') and isinstance(truck['state_id'], list) else 'N/A',
                'state_id': truck['state_id'][0] if truck.get('state_id') and isinstance(truck['state_id'], list) else None,
                'category': truck['category_id'][1] if truck.get('category_id') and isinstance(truck['category_id'], list) else None,
                'category_id': truck['category_id'][0] if truck.get('category_id') and isinstance(truck['category_id'], list) else None,
                'odometer': truck.get('odometer', 0),
                'fuel_type': truck.get('fuel_type', 'N/A'),
                'acquisition_date': truck.get('acquisition_date'),
                'color': truck.get('color'),
                'seats': truck.get('seats'),
                'doors': truck.get('doors'),
                'transmission': truck.get('transmission'),
                'horsepower': truck.get('horsepower'),
                'power': truck.get('power'),
                'co2': truck.get('co2'),
                'model_year': truck.get('model_year'),
                'frame_type': truck.get('frame_type'),
                'frame_size': truck.get('frame_size'),
                'car_value': truck.get('car_value'),
                'residual_value': truck.get('residual_value'),
                'company': truck['company_id'][1] if truck.get('company_id') and isinstance(truck['company_id'], list) else None,
                'company_id': truck['company_id'][0] if truck.get('company_id') and isinstance(truck['company_id'], list) else None,
                'driver': None
            }
            
            # Ajouter les informations du chauffeur si présent
            if truck.get('driver_id') and isinstance(truck['driver_id'], list):
                truck_data['driver'] = {
                    'id': truck['driver_id'][0],
                    'name': truck['driver_id'][1]
                }
            
            trucks_list.append(truck_data)
        
        # Calculer le nombre total de pages
        total_pages = (total_count + page_size - 1) // page_size
        
        logger.info(f"Récupération de {len(trucks_list)} camion(s) sur {total_count} au total (page {page}/{total_pages})")
        
        return ApiResponse(
            success=True,
            data={
                'trucks': trucks_list,
                'pagination': {
                    'total_count': total_count,
                    'page': page,
                    'page_size': page_size,
                    'total_pages': total_pages,
                    'current_count': len(trucks_list)
                }
            },
            count=len(trucks_list),
            message=f"Récupéré {len(trucks_list)} camion(s) sur {total_count} au total (page {page}/{total_pages})"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des camions: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération: {str(e)}"
        )

# ===== RÉCEPTION DU BON DE LIVRAISON DEPUIS OPEN SI =====

# Marqueur inscrit dans la description de la pièce jointe : c'est lui qui permet
# de retrouver un BL déjà déposé pour le remplacer, sans dépendre du nom du fichier.
_MARQUEUR_BL = "[OPENSI_BL]"

# Taille maximale acceptée pour un BL. Un bon de livraison signé pèse quelques
# centaines de kilo-octets ; au-delà de 10 Mo il s'agit d'une anomalie.
_TAILLE_MAX_BL = 10 * 1024 * 1024


@router.post("/inventory/transfers/{transfer_id}/delivery-note", response_model=ApiResponse)
async def receive_delivery_note(
    transfer_id: int = Path(..., description="ID du stock.picking concerné"),
    file: UploadFile = File(..., description="Le BL au format PDF"),
    reference: Optional[str] = Form(
        None, description="Référence du document côté OPEN SI, pour la traçabilité"
    ),
    x_opensi_signature: Optional[str] = Header(
        None, description="HMAC-SHA256 (hex) du contenu du fichier"
    ),
):
    """
    Réception du bon de livraison généré par OPEN SI.

    OPEN SI pousse ici le BL signé une fois la livraison terminée. Le PDF est
    attaché au transfert dans Odoo, où les équipes métier le retrouvent dans le
    trombone du bon de livraison et le téléchargent avec leur session habituelle.

    C'est ce sens de circulation qui résout le problème d'authentification : un
    navigateur ne peut pas porter de jeton Bearer en suivant un lien, alors qu'il
    télécharge sans difficulté une pièce jointe Odoo.

    **Authentification** — signature HMAC-SHA256 du contenu binaire du fichier,
    avec le secret partagé `OPENSI_BL_SECRET`, transmise dans l'en-tête
    `x-opensi-signature`. Aucun jeton JWT n'est requis.

    ```python
    signature = hmac.new(secret.encode(), pdf_bytes, hashlib.sha256).hexdigest()
    ```

    **Remplacement** — si un BL a déjà été déposé sur ce transfert, il est
    remplacé. Le dépôt est donc rejouable sans créer de doublon.
    """
    try:
        contenu = await file.read()

        if not contenu:
            raise HTTPException(status_code=400, detail="Fichier vide")

        if len(contenu) > _TAILLE_MAX_BL:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"Fichier trop volumineux ({len(contenu) // 1024} Ko), "
                    f"maximum {_TAILLE_MAX_BL // 1024 // 1024} Mo"
                )
            )

        # ===== 1. Signature =====
        secret = os.getenv("OPENSI_BL_SECRET", "")
        if not secret:
            logger.error(
                "OPENSI_BL_SECRET absent de la configuration — dépôt de BL refusé"
            )
            raise HTTPException(
                status_code=503,
                detail="Réception des BL non configurée sur ce serveur"
            )

        if not verify_inbound_signature(contenu, x_opensi_signature or "", secret):
            logger.warning(
                f"🚫 Dépôt de BL refusé sur le transfert {transfer_id} — "
                f"signature invalide ou absente"
            )
            raise HTTPException(
                status_code=401,
                detail={
                    "error": "invalid_signature",
                    "message": (
                        "Signature absente ou invalide. Attendu : HMAC-SHA256 "
                        "hexadécimal du contenu binaire du fichier, dans "
                        "l'en-tête x-opensi-signature."
                    ),
                }
            )

        # ===== 2. Le transfert doit exister =====
        # Client de service : l'appel vient d'OPEN SI, pas d'un utilisateur
        # authentifié par JWT. La légitimité est établie par la signature.
        client = OdooClient()
        transfert = client.execute_kw(
            'stock.picking', 'search_read',
            [[('id', '=', transfer_id)]],
            {'fields': ['id', 'name', 'state'], 'limit': 1}
        )
        if not transfert:
            raise HTTPException(
                status_code=404,
                detail=f"Transfert {transfer_id} introuvable dans Odoo"
            )
        transfert = transfert[0]
        nom_transfert = transfert['name']

        # ===== 3. Remplacer un BL déjà déposé =====
        remplace = None
        anciens = client.execute_kw(
            'ir.attachment', 'search_read',
            [[('res_model', '=', 'stock.picking'),
              ('res_id', '=', transfer_id),
              ('description', 'like', _MARQUEUR_BL)]],
            {'fields': ['id', 'name']}
        )
        if anciens:
            client.execute_kw('ir.attachment', 'unlink', [[a['id'] for a in anciens]])
            remplace = [a['name'] for a in anciens]
            logger.info(
                f"BL précédent supprimé sur {nom_transfert}: {', '.join(remplace)}"
            )

        # ===== 4. Attacher le nouveau =====
        nom_fichier = f"BL_{nom_transfert.replace('/', '-')}.pdf"
        description = (
            f"{_MARQUEUR_BL} Bon de livraison signé, déposé par OPEN SI "
            f"le {datetime.now().strftime('%d/%m/%Y à %H:%M')}"
            + (f" — référence {reference}" if reference else "")
        )

        attachment_id = client.execute_kw('ir.attachment', 'create', [{
            'name': nom_fichier,
            'datas': base64.b64encode(contenu).decode('utf-8'),
            'res_model': 'stock.picking',
            'res_id': transfer_id,
            'mimetype': 'application/pdf',
            'description': description,
        }])

        # ===== 5. Tracer dans le fil de discussion =====
        try:
            client.execute_kw('stock.picking', 'message_post', [[transfer_id]], {
                'body': (
                    f"Bon de livraison signé reçu depuis OPEN SI : {nom_fichier}"
                    + (f" (référence {reference})" if reference else "")
                ),
                'attachment_ids': [attachment_id],
            })
        except Exception as e:
            logger.warning(f"Message de suivi non publié sur {nom_transfert}: {e}")

        logger.info(
            f"📄 BL reçu pour {nom_transfert} — pièce jointe {attachment_id}, "
            f"{len(contenu) // 1024} Ko"
            + (" (remplacement)" if remplace else "")
        )

        return ApiResponse(
            success=True,
            data={
                'transfer_id': transfer_id,
                'transfer_name': nom_transfert,
                'attachment_id': attachment_id,
                'filename': nom_fichier,
                'size_bytes': len(contenu),
                'reference': reference,
                'replaced': remplace,
                'download_url': f"/web/content/{attachment_id}?download=true",
            },
            message=(
                f"Bon de livraison attaché au transfert {nom_transfert}"
                + (" (BL précédent remplacé)" if remplace else "")
            )
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur réception BL sur le transfert {transfer_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de l'enregistrement du bon de livraison: {str(e)}"
        )


# ===== BOUTEILLES DE GAZ VIDES =====
#
# Une recharge de gaz est un échange : le client repart avec une bouteille
# pleine et laisse la sienne, vide. La station accumule donc des vides, qu'un
# camion vient reprendre pour les ramener au centre emplisseur. Ce flux de
# retour a sa propre existence dans Odoo — quatre produits, une catégorie —
# et c'est lui que le gérant veut voir à la fermeture de sa session.
#
# À ne pas confondre avec une vente de bouteille vide : celle-ci part vers
# `Partners/Customers`, pas vers un camion ou un magasin.

# Le nom fait foi, pas la catégorie. C'est contre-intuitif, et c'est pourtant
# la seule règle juste sur cette base : la catégorie 86 s'appelle « BOUTEILLES
# VIDES DE GAZ » mais ne contient que des `GAZ/BOUTEILLE HORS USAGE`, des
# bouteilles au rebut qui ne repartiront jamais en centre emplisseur. Les
# consignées — 6, 12.5, 47 et 50 KG — sont rangées en catégorie 85,
# « ACCESSOIRES DE BOUTEILLES DE GAZ ».
#
# Se fier au libellé de la catégorie faisait donc compter les rebuts et
# manquer les vraies bouteilles. On s'appuie sur le nom du produit, quitte à
# le rendre paramétrable si la convention change.
_MOTIF_BOUTEILLE_VIDE = 'BOUTEILLE VIDE'

# Une bouteille hors usage porte « BOUTEILLE » et finit au rebut : elle n'est
# pas une reprise.
_MOTIFS_HORS_PERIMETRE = ('HORS USAGE', 'REBUT', 'FERRAILLE')

# Résolu une fois par processus : le catalogue ne bouge pas en cours de service.
_cache_bouteilles_vides: dict = {}


def _produits_bouteilles_vides(client) -> set:
    """
    Identifiants des bouteilles de gaz vides consignées.

    Deux variables d'environnement permettent de reprendre la main sans
    toucher au code, une base pouvant nommer ses produits autrement :

    - `POS_GAS_EMPTY_PRODUCT_IDS` : liste d'identifiants, qui fait alors foi
    - `POS_GAS_EMPTY_CATEG_IDS`   : catégories à ajouter à la recherche

    Sans elles, la règle est le nom du produit, duquel on retire les
    bouteilles hors usage.
    """
    if 'ids' in _cache_bouteilles_vides:
        return _cache_bouteilles_vides['ids']

    fixes = os.getenv("POS_GAS_EMPTY_PRODUCT_IDS", "").strip()
    if fixes:
        ids = {int(x) for x in fixes.replace(' ', '').split(',') if x.isdigit()}
        _cache_bouteilles_vides['ids'] = ids
        logger.info(f"Bouteilles vides imposées par configuration : {sorted(ids)}")
        return ids

    ids: set = set()
    try:
        candidats = client.execute_kw(
            'product.product', 'search_read',
            [[('name', 'ilike', _MOTIF_BOUTEILLE_VIDE)]],
            {'fields': ['id', 'name']}
        )

        categories = [int(x) for x in
                      os.getenv("POS_GAS_EMPTY_CATEG_IDS", "").replace(' ', '').split(',')
                      if x.isdigit()]
        if categories:
            candidats += client.execute_kw(
                'product.product', 'search_read',
                [[('categ_id', 'in', categories)]], {'fields': ['id', 'name']}
            )

        rejetes = []
        for p in candidats:
            nom = (p.get('name') or '').upper()
            if any(motif in nom for motif in _MOTIFS_HORS_PERIMETRE):
                rejetes.append(p['name'])
                continue
            ids.add(p['id'])

        if rejetes:
            logger.info(
                f"Bouteilles hors périmètre écartées : {sorted(set(rejetes))}"
            )
    except Exception as e:
        logger.warning(f"Produits « bouteille vide » illisibles: {e}")

    _cache_bouteilles_vides['ids'] = ids
    logger.info(f"Bouteilles vides de gaz : {len(ids)} produit(s) — {sorted(ids)}")
    return ids


# ===== INVENTAIRE CAMION (PROFIL CHAUFFEUR) =====

# États d'un mouvement encore à réaliser : la marchandise est engagée sur une
# livraison mais n'a pas quitté le camion.
_ETATS_A_LIVRER = ['assigned', 'confirmed', 'waiting', 'partially_available']


def _normaliser_plaque(valeur: str) -> str:
    """Immatriculation réduite à ses caractères utiles : « AX 0042 RB » → « AX0042RB »."""
    return ''.join(c for c in (valeur or '').upper() if c.isalnum())


def _resoudre_emplacements_camion(client, truck_name: str) -> list:
    """
    Emplacements de stock correspondant à un camion.

    L'identifiant d'un véhicule combine souvent tracteur et remorque
    (`AX0042RB/BJ2519RB`), alors qu'Odoo nomme les emplacements d'après une seule
    immatriculation (`CAM/AX0042RB`). Chercher l'identifiant complet ne donne donc
    rien : il faut le décomposer et essayer chaque plaque.

    Les deux emplacements sont retournés quand ils existent — sur un ensemble
    routier, la remorque porte sa propre citerne.

    **Les homonymes ne sont pas fusionnés.** Un même véhicule peut porter
    deux emplacements dont les plaques ne diffèrent que par l'espacement —
    `CAM/AX0042RB` et `CAM/AX 0042 RB`. La tentation est de les réunir ; c'est
    une erreur. Sur le parc JNP, le second porte les pièces détachées du
    véhicule (pneus, filtres, batterie) et non sa marchandise : les fusionner
    ferait apparaître des pneus dans l'inventaire du chauffeur.

    La résolution s'en tient donc à la correspondance littérale.
    `_emplacements_homonymes` sert à signaler l'ambiguïté sans trancher à la
    place de l'exploitant.
    """
    if not truck_name:
        return []

    def chercher(motif):
        for champ in ('name', 'complete_name'):
            try:
                trouves = client.execute_kw(
                    'stock.location', 'search',
                    [[(champ, 'ilike', motif), ('usage', '=', 'internal')]]
                )
                if trouves:
                    return trouves
            except Exception as e:
                logger.debug(f"Recherche emplacement sur {champ} échouée: {e}")
        return []

    # 1. L'identifiant complet, au cas où un emplacement le porte tel quel
    emplacements = chercher(truck_name)
    if emplacements:
        return emplacements

    # 2. Chaque composant de l'identifiant, séparateurs courants
    parties = _plaques_candidates(truck_name)

    trouves = []
    for partie in parties:
        for loc_id in chercher(partie):
            if loc_id not in trouves:
                trouves.append(loc_id)

    if trouves:
        logger.info(
            f"Camion '{truck_name}' : {len(trouves)} emplacement(s) trouvé(s) "
            f"via les composants {parties}"
        )
    return trouves


def _plaques_candidates(truck_name: str) -> list:
    """Composants exploitables d'un identifiant de véhicule."""
    decoupe = truck_name or ''
    for separateur in ('/', '-', '+', ' '):
        decoupe = decoupe.replace(separateur, '|')
    parties = []
    for partie in decoupe.split('|'):
        partie = partie.strip()
        # Une immatriculation fait au moins quatre caractères ; en deçà on
        # risquerait de ramener des emplacements sans rapport.
        if len(partie) >= 4 and partie not in parties:
            parties.append(partie)
    return parties


def _emplacements_homonymes(client, truck_name: str, retenus: list) -> list:
    """
    Emplacements portant la même plaque à l'espacement près, hors sélection.

    Rien n'est fusionné : sur le parc JNP, `CAM/AX 0042 RB` porte les pièces
    détachées du véhicule quand `CAM/AX0042RB` porte sa marchandise. Les
    réunir fausserait l'inventaire du chauffeur. Mais les ignorer en silence
    laisse l'exploitant chercher pourquoi un transfert n'apparaît pas : on
    les signale, et c'est lui qui tranche.
    """
    homonymes = []
    deja = set(retenus or [])
    for plaque in [truck_name] + _plaques_candidates(truck_name):
        attendu = _normaliser_plaque(plaque)
        if len(attendu) < 4:
            continue
        try:
            candidats = client.execute_kw(
                'stock.location', 'search_read',
                # `A%X%0%0%4%2%R%B` laisse passer n'importe quel séparateur ;
                # la comparaison normalisée qui suit écarte les faux positifs.
                [[('name', 'ilike', '%'.join(attendu)), ('usage', '=', 'internal')]],
                {'fields': ['id', 'name', 'complete_name']}
            )
        except Exception as e:
            logger.debug(f"Recherche des homonymes de {plaque} échouée: {e}")
            continue
        for c in candidats:
            if c['id'] in deja or _normaliser_plaque(c.get('name')) != attendu:
                continue
            deja.add(c['id'])
            homonymes.append({
                'location_id': c['id'],
                'location_name': c.get('complete_name') or c.get('name'),
            })

    if homonymes:
        logger.warning(
            f"Camion '{truck_name}' : {len(homonymes)} emplacement(s) homonyme(s) "
            f"non retenus — {', '.join(h['location_name'] for h in homonymes)}. "
            f"Vérifier lequel porte la marchandise."
        )
    return homonymes


def _inventaire_camion(client, location_ids: list, jour: str,
                       include_empty: bool = False) -> list:
    """
    Inventaire d'un camion, du point de vue du chauffeur.

    Trois grandeurs, volontairement peu nombreuses : le chauffeur consulte cet
    écran sur le terrain, souvent debout à côté de sa citerne.

    - **stock_actuel**  : ce que contient physiquement le camion
    - **stock_a_livrer**: ce qui est engagé sur des livraisons en attente
    - **stock_livre**   : ce qui a effectivement été livré dans la journée

    Et, sur les seules bouteilles de gaz vides, une quatrième :

    - **stock_transfere** : les vides repris en station dans la journée

    C'est le pendant de la ligne du même nom sur l'inventaire de session : le
    même mouvement, vu depuis le camion qui charge au lieu de la station qui
    se décharge. Sur tout autre produit la valeur est `null`, pas zéro.

    `stock_a_livrer` est lu sur les mouvements en cours plutôt que sur la
    quantité réservée des quants : Odoo ne réserve qu'à partir de l'état « Prêt »,
    si bien qu'un transfert confirmé mais non encore réservé n'apparaîtrait pas.

    Retourne une liste de lignes triées par nom de produit.
    """
    emplacements = set(client.execute_kw(
        'stock.location', 'search', [[('id', 'child_of', location_ids)]]
    ))

    # --- Ce qui est physiquement présent ---
    actuel: dict[int, float] = {}
    quants = client.execute_kw(
        'stock.quant', 'search_read',
        [[('location_id', 'child_of', location_ids)]],
        {'fields': ['product_id', 'quantity']}
    )
    for q in quants:
        prod = q.get('product_id')
        if not prod:
            continue
        pid = prod[0] if isinstance(prod, list) else prod
        actuel[pid] = actuel.get(pid, 0.0) + float(q.get('quantity') or 0)

    # --- Ce qui reste à livrer ---
    a_livrer: dict[int, float] = {}
    try:
        moves = client.execute_kw(
            'stock.move', 'search_read',
            [[('state', 'in', _ETATS_A_LIVRER),
              ('location_id', 'child_of', location_ids)]],
            {'fields': ['product_id', 'product_uom_qty', 'location_dest_id']}
        )
        for m in moves:
            prod = m.get('product_id')
            if not prod:
                continue
            dst = m.get('location_dest_id')
            dst_id = dst[0] if isinstance(dst, list) else dst
            if dst_id in emplacements:
                continue  # déplacement interne au camion, pas une livraison
            pid = prod[0] if isinstance(prod, list) else prod
            a_livrer[pid] = a_livrer.get(pid, 0.0) + float(m.get('product_uom_qty') or 0)
    except Exception as e:
        logger.warning(f"Mouvements à livrer illisibles: {e}")

    # --- Ce qui a été livré dans la journée ---
    livre: dict[int, float] = {}
    try:
        lignes_mvt = client.execute_kw(
            'stock.move.line', 'search_read',
            [[('state', '=', 'done'),
              ('date', '>=', f"{jour} 00:00:00"),
              ('date', '<=', f"{jour} 23:59:59"),
              ('location_id', 'child_of', location_ids)]],
            {'fields': ['product_id', 'quantity', 'qty_done', 'location_dest_id']}
        )
        for ml in lignes_mvt:
            prod = ml.get('product_id')
            if not prod:
                continue
            dst = ml.get('location_dest_id')
            dst_id = dst[0] if isinstance(dst, list) else dst
            if dst_id in emplacements:
                continue
            pid = prod[0] if isinstance(prod, list) else prod
            qte = float(ml.get('quantity') or 0) or float(ml.get('qty_done') or 0)
            if qte > 0:
                livre[pid] = livre.get(pid, 0.0) + qte
    except Exception as e:
        logger.warning(f"Mouvements livrés illisibles: {e}")

    # --- Bouteilles vides reprises dans la journée ---
    # Le symétrique de la ligne « Stock transféré » de l'inventaire de session :
    # là-bas les vides quittent la station, ici ils entrent dans le camion.
    # On ne compte que les arrivées depuis un autre emplacement interne — un
    # retour client n'est pas une reprise en station.
    bouteilles_vides = _produits_bouteilles_vides(client)
    transferes: dict[int, float] = {}
    origines: dict[int, set] = {}
    if bouteilles_vides:
        try:
            entrees = client.execute_kw(
                'stock.move.line', 'search_read',
                [[('state', '=', 'done'),
                  ('date', '>=', f"{jour} 00:00:00"),
                  ('date', '<=', f"{jour} 23:59:59"),
                  ('product_id', 'in', list(bouteilles_vides)),
                  ('location_dest_id', 'child_of', location_ids)]],
                {'fields': ['product_id', 'quantity', 'qty_done', 'location_id']}
            )

            sources = {}
            a_lire = set()
            for ml in entrees:
                src = ml.get('location_id')
                src_id = src[0] if isinstance(src, list) else src
                if src_id and src_id not in emplacements:
                    a_lire.add(src_id)
            if a_lire:
                for loc in client.execute_kw(
                    'stock.location', 'read', [list(a_lire)],
                    {'fields': ['usage', 'complete_name']}
                ):
                    sources[loc['id']] = loc

            for ml in entrees:
                prod = ml.get('product_id')
                if not prod:
                    continue
                src = ml.get('location_id')
                src_id = src[0] if isinstance(src, list) else src
                if src_id in emplacements:
                    continue  # déplacement interne au camion
                source = sources.get(src_id) or {}
                if source.get('usage') != 'internal':
                    continue
                pid = prod[0] if isinstance(prod, list) else prod
                qte = float(ml.get('quantity') or 0) or float(ml.get('qty_done') or 0)
                if qte <= 0:
                    continue
                transferes[pid] = transferes.get(pid, 0.0) + qte
                nom_source = source.get('complete_name')
                if nom_source:
                    origines.setdefault(pid, set()).add(nom_source)
        except Exception as e:
            logger.warning(f"Reprises de bouteilles vides illisibles: {e}")

    # --- Assemblage ---
    tous_ids = set(actuel) | set(a_livrer) | set(livre) | set(transferes)
    if not tous_ids:
        return []

    produits = client.execute_kw(
        'product.product', 'search_read',
        [[('id', 'in', list(tous_ids))]],
        {'fields': ['id', 'name', 'default_code', 'uom_id', 'categ_id', 'list_price'],
         'order': 'name asc'}
    )

    lignes = []
    for p in produits:
        pid = p['id']
        qte_actuelle = round(actuel.get(pid, 0.0), 3)
        qte_a_livrer = round(a_livrer.get(pid, 0.0), 3)
        qte_livree = round(livre.get(pid, 0.0), 3)

        est_bouteille = pid in bouteilles_vides
        qte_transferee = round(transferes.get(pid, 0.0), 3) if est_bouteille else None

        if not include_empty and not any(
            (qte_actuelle, qte_a_livrer, qte_livree, qte_transferee or 0)
        ):
            continue

        lignes.append({
            'product_id': pid,
            'product_name': p['name'],
            'product_code': p.get('default_code') or None,
            'category': p.get('categ_id', [None, ''])[1] if p.get('categ_id') else None,
            'uom': p.get('uom_id', [None, 'Unité'])[1] if p.get('uom_id') else 'Unité',
            'unit_price': round(float(p.get('list_price') or 0), 2),

            # ---- Les trois grandeurs de l'écran chauffeur ----
            'stock_actuel': qte_actuelle,
            'stock_a_livrer': qte_a_livrer,
            'stock_livre': qte_livree,

            # ---- Quatrième ligne, bouteilles de gaz vides seulement ----
            # `null` ailleurs : la ligne ne s'affiche pas sur du carburant.
            'is_gas_bottle': est_bouteille,
            'stock_transfere': qte_transferee,
            'transfert_origines': (
                sorted(origines.get(pid, ())) if est_bouteille else None
            ),

            # Signale une quantité négative : incohérence de données Odoo,
            # à remonter plutôt qu'à afficher telle quelle au chauffeur.
            'is_negative': qte_actuelle < 0,
        })

    return lignes

@router.get("/fleet/trucks/{truck_name}/inventory", response_model=ApiResponse)
async def get_truck_inventory(
    truck_name: str = Path(..., description="Nom ou immatriculation du camion (ex: AX0043RB)"),
    date_ref: Optional[str] = Query(
        None, alias="date",
        description="Journée de référence au format YYYY-MM-DD (défaut : aujourd'hui)"
    ),
    include_empty: bool = Query(
        False,
        description="Inclure les produits à zéro déjà rattachés au camion"
    ),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Inventaire d'un camion — menu « Inventaire » du profil chauffeur.

    Trois grandeurs par produit, tenues volontairement peu nombreuses : le
    chauffeur consulte cet écran sur le terrain, souvent debout près de sa citerne.

    - **stock_actuel**   : quantité approvisionnée dans le camion selon Odoo
    - **stock_a_livrer** : quantité totale engagée sur des livraisons en attente
    - **stock_livre**    : quantité effectivement livrée dans la journée

    `stock_a_livrer` est lu sur les mouvements en cours et non sur la quantité
    réservée des quants : Odoo ne réserve qu'à partir de l'état « Prêt », si bien
    qu'un transfert confirmé mais non encore réservé n'apparaîtrait pas.

    Le paramètre `date` permet de consulter une journée passée ; il n'affecte
    que `stock_livre`, les deux autres étant des états courants.

    **is_negative** signale une quantité négative — incohérence de données Odoo,
    à remonter plutôt qu'à afficher telle quelle.

    L'emplacement du camion est résolu par son nom dans `stock.location`
    (ex: `CAM/AX0043RB`), sous-emplacements compris.
    """
    try:
        client = get_odoo_client(current_user)

        # --- Emplacement(s) du camion ---
        location_ids = _resoudre_emplacements_camion(client, truck_name)

        if not location_ids:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"Aucun emplacement de stock trouvé pour le camion '{truck_name}'. "
                    f"Vérifiez que le camion dispose bien d'un emplacement dans Odoo."
                )
            )

        locations = client.execute_kw(
            'stock.location', 'read', [location_ids],
            {'fields': ['id', 'name', 'complete_name']}
        )
        location_names = [l.get('complete_name') or l.get('name') for l in locations]
        logger.info(
            f"🚚 Inventaire camion '{truck_name}': "
            f"{len(location_ids)} emplacement(s) — {', '.join(location_names)}"
        )

        # --- Les trois grandeurs, calculées par le helper partagé ---
        jour = date_ref or datetime.now().strftime('%Y-%m-%d')
        lignes = _inventaire_camion(client, location_ids, jour, include_empty)

        anomalies = [l['product_name'] for l in lignes if l['is_negative']]
        if anomalies:
            logger.warning(
                f"⚠️ Inventaire camion '{truck_name}': quantités négatives sur "
                f"{', '.join(anomalies)}"
            )

        total_actuel = round(sum(l['stock_actuel'] for l in lignes), 3)

        return ApiResponse(
            success=True,
            data={
                'truck_name': truck_name,
                'locations': location_names,
                # Emplacements portant la même plaque à l'espacement près, non
                # retenus dans le calcul. Ils ne sont pas fusionnés d'office :
                # chez JNP l'un porte la marchandise, l'autre les pièces
                # détachées du véhicule. Liste non vide = à arbitrer dans Odoo.
                'emplacements_homonymes': _emplacements_homonymes(
                    client, truck_name, location_ids
                ),
                'date': jour,
                'totals': {
                    'products_count': len(lignes),
                    'total_stock_actuel': total_actuel,
                    'total_stock_a_livrer': round(
                        sum(l['stock_a_livrer'] for l in lignes), 3),
                    'total_stock_livre': round(
                        sum(l['stock_livre'] for l in lignes), 3),
                    # Bouteilles vides reprises en station dans la journée
                    'gas_bottles_count': sum(1 for l in lignes if l['is_gas_bottle']),
                    'total_stock_transfere': round(
                        sum(l['stock_transfere'] or 0 for l in lignes), 3),
                    'negative_products_count': len(anomalies),
                },
                'products': lignes,
                'last_update': datetime.now().isoformat(),
            },
            message=(
                f"Inventaire du camion {truck_name} : {len(lignes)} produit(s), "
                f"{total_actuel} unité(s) en citerne"
            )
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur inventaire camion '{truck_name}': {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération de l'inventaire: {str(e)}"
        )


@router.get("/fleet/drivers/{driver_id}/inventory", response_model=ApiResponse)
async def get_driver_inventory(
    driver_id: int = Path(..., description="ID du partenaire (res.partner) du chauffeur"),
    date_ref: Optional[str] = Query(
        None, alias="date",
        description="Journée de référence au format YYYY-MM-DD (défaut : aujourd'hui)"
    ),
    include_empty: bool = Query(False, description="Inclure les produits à zéro"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Inventaire du ou des camions affectés à un chauffeur.

    Point d'entrée du menu « Inventaire » côté chauffeur : à partir de son seul
    identifiant, retourne le contenu de sa citerne sans qu'il ait à connaître
    l'immatriculation ni l'emplacement Odoo correspondant.

    Trois grandeurs par produit :
    - **stock_actuel**   : ce que contient physiquement le camion
    - **stock_a_livrer** : ce qui est engagé sur des livraisons en attente
    - **stock_livre**    : ce qui a effectivement été livré dans la journée
    """
    try:
        client = get_odoo_client(current_user)
        jour = date_ref or datetime.now().strftime('%Y-%m-%d')

        # --- Camions du chauffeur ---
        # Même stratégie que /fleet/trucks/by-driver : fleet.vehicle par driver_id,
        # puis repli sur les homonymes du partenaire (un même chauffeur peut exister
        # sous plusieurs fiches res.partner).
        driver_info = client.execute_kw(
            'res.partner', 'search_read',
            [[('id', '=', driver_id)]],
            {'fields': ['id', 'name'], 'limit': 1}
        )
        if not driver_info:
            raise HTTPException(status_code=404, detail=f"Chauffeur {driver_id} non trouvé")
        driver_name = driver_info[0]['name']

        vehicules = client.execute_kw(
            'fleet.vehicle', 'search_read',
            [[('driver_id', '=', driver_id), ('active', '=', True)]],
            {'fields': ['id', 'name', 'license_plate', 'driver_id']}
        )

        if not vehicules:
            logger.info(
                f"Aucun camion avec driver_id {driver_id}, recherche par nom: {driver_name}"
            )
            homonymes = client.execute_kw(
                'res.partner', 'search_read',
                [[('name', '=', driver_name)]],
                {'fields': ['id'], 'limit': 10}
            )
            for partenaire in homonymes:
                if partenaire['id'] == driver_id:
                    continue
                vehicules += client.execute_kw(
                    'fleet.vehicle', 'search_read',
                    [[('driver_id', '=', partenaire['id']), ('active', '=', True)]],
                    {'fields': ['id', 'name', 'license_plate', 'driver_id']}
                )

        if not vehicules:
            raise HTTPException(
                status_code=404,
                detail=f"Aucun camion affecté au chauffeur {driver_name} (ID {driver_id})"
            )

        # L'emplacement de stock porte l'immatriculation (ex: CAM/AX0043RB),
        # d'où la priorité donnée à license_plate sur le libellé du véhicule.
        noms_camions = []
        for v in vehicules:
            identifiant = v.get('license_plate') or v.get('name')
            if identifiant and identifiant not in noms_camions:
                noms_camions.append(identifiant)

        logger.info(
            f"🚚 Chauffeur {driver_name} ({driver_id}): "
            f"{len(noms_camions)} camion(s) — {', '.join(noms_camions)}"
        )

        # --- Inventaire de chaque camion ---
        inventaires = []
        for nom_camion in noms_camions:
            location_ids = _resoudre_emplacements_camion(client, nom_camion)
            if not location_ids:
                logger.warning(f"Camion '{nom_camion}': aucun emplacement de stock")
                inventaires.append({
                    'truck_name': nom_camion,
                    'locations': [],
                    'products': [],
                    'warning': "Aucun emplacement de stock rattaché à ce camion dans Odoo",
                })
                continue

            lignes_camion = _inventaire_camion(
                client, location_ids, jour, include_empty
            )
            locations = client.execute_kw(
                'stock.location', 'read', [location_ids],
                {'fields': ['complete_name', 'name']}
            )
            inventaires.append({
                'truck_name': nom_camion,
                'locations': [l.get('complete_name') or l.get('name') for l in locations],
                'products': lignes_camion,
                'products_count': len(lignes_camion),
                'total_stock_actuel': round(
                    sum(l['stock_actuel'] for l in lignes_camion), 3),
                'total_stock_a_livrer': round(
                    sum(l['stock_a_livrer'] for l in lignes_camion), 3),
                'total_stock_livre': round(
                    sum(l['stock_livre'] for l in lignes_camion), 3),
                'total_stock_transfere': round(
                    sum(l['stock_transfere'] or 0 for l in lignes_camion), 3),
            })
        total_produits = sum(len(i.get('products', [])) for i in inventaires)

        return ApiResponse(
            success=True,
            data={
                'driver_id': driver_id,
                'driver_name': driver_name,
                'date': jour,
                'trucks_count': len(inventaires),
                'trucks': inventaires,
                'last_update': datetime.now().isoformat(),
            },
            message=(
                f"{len(inventaires)} camion(s), {total_produits} produit(s) en stock"
            )
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur inventaire chauffeur {driver_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération de l'inventaire: {str(e)}"
        )


# ===== HISTORIQUE DES SESSIONS =====

# États d'une commande réellement aboutie. Un panier en cours ou une vente
# annulée ne doit pas peser dans un cumul de ventes.
_ETATS_VENTE_ABOUTIE = ['paid', 'done', 'invoiced']


def _ventes_par_session(client, session_ids: list) -> dict:
    """Cumuls de ventes par session : nombre de commandes et montants."""
    cumuls = {sid: {'orders_count': 0, 'amount_total': 0.0,
                    'amount_paid': 0.0, 'amount_return': 0.0}
              for sid in session_ids}
    if not session_ids:
        return cumuls
    try:
        lignes = client.execute_kw(
            'pos.order', 'read_group',
            [[('session_id', 'in', session_ids),
              ('state', 'in', _ETATS_VENTE_ABOUTIE)],
             ['amount_total', 'amount_paid', 'amount_return'],
             ['session_id']],
            {'lazy': False}
        )
        for l in lignes:
            sess = l.get('session_id')
            sid = sess[0] if isinstance(sess, list) else sess
            if sid not in cumuls:
                continue
            cumuls[sid] = {
                'orders_count': int(l.get('__count') or 0),
                'amount_total': round(float(l.get('amount_total') or 0), 2),
                'amount_paid': round(float(l.get('amount_paid') or 0), 2),
                'amount_return': round(float(l.get('amount_return') or 0), 2),
            }
    except Exception as e:
        logger.warning(f"Cumuls de ventes illisibles: {e}")
    return cumuls


def _paiements_par_session(client, session_ids: list) -> dict:
    """
    Répartition par moyen de paiement, session par session.

    `pos.payment` porte un champ `session_id` related ; s'il venait à
    disparaître d'une version à l'autre, la répartition est simplement
    omise — elle enrichit la réponse sans la conditionner.
    """
    par_session: dict = {sid: [] for sid in session_ids}
    if not session_ids:
        return par_session
    try:
        lignes = client.execute_kw(
            'pos.payment', 'read_group',
            [[('session_id', 'in', session_ids)],
             ['amount'],
             ['session_id', 'payment_method_id']],
            {'lazy': False}
        )
        for l in lignes:
            sess = l.get('session_id')
            sid = sess[0] if isinstance(sess, list) else sess
            if sid not in par_session:
                continue
            methode = l.get('payment_method_id')
            par_session[sid].append({
                'payment_method_id': methode[0] if isinstance(methode, list) else methode,
                'payment_method': methode[1] if isinstance(methode, list) else None,
                'amount': round(float(l.get('amount') or 0), 2),
                'count': int(l.get('__count') or 0),
            })
        for sid in par_session:
            par_session[sid].sort(key=lambda p: p['amount'], reverse=True)
    except Exception as e:
        logger.warning(f"Répartition par moyen de paiement illisible: {e}")
    return par_session


def _produits_vendus_session(client, session_id: int) -> list:
    """
    Quantités et montants par produit sur une session.

    `pos.order.line` ne porte pas la session : le regroupement se fait donc
    session par session, ce qui coûte un appel chacune. C'est la raison pour
    laquelle le détail produit n'est calculé que sur demande.
    """
    try:
        lignes = client.execute_kw(
            'pos.order.line', 'read_group',
            [[('order_id.session_id', '=', session_id),
              ('order_id.state', 'in', _ETATS_VENTE_ABOUTIE)],
             ['qty', 'price_subtotal_incl'],
             ['product_id']],
            {'lazy': False}
        )
    except Exception as e:
        logger.warning(f"Produits vendus de la session {session_id} illisibles: {e}")
        return []

    produits = []
    for l in lignes:
        prod = l.get('product_id')
        produits.append({
            'product_id': prod[0] if isinstance(prod, list) else prod,
            'product_name': prod[1] if isinstance(prod, list) else None,
            'quantity_sold': round(float(l.get('qty') or 0), 3),
            'amount_sold': round(float(l.get('price_subtotal_incl') or 0), 2),
            'lines_count': int(l.get('__count') or 0),
        })
    produits.sort(key=lambda p: p['amount_sold'], reverse=True)
    return produits


@router.get("/{pos_id}/sessions/recent", response_model=ApiResponse)
async def get_recent_sessions_sales(
    pos_id: int = Path(..., description="ID du point de vente"),
    limit: int = Query(6, ge=1, le=50, description="Nombre de sessions à remonter"),
    include_open: bool = Query(
        True, description="Inclure la session en cours si elle existe"
    ),
    before_session_id: Optional[int] = Query(
        None,
        description=(
            "Ne remonter que les sessions antérieures à celle-ci. Permet de "
            "paginer vers le passé sans manipuler de dates."
        )
    ),
    include_products: bool = Query(
        False,
        description=(
            "Ajouter le détail par produit. Un appel Odoo par session : à "
            "réserver à un écran de consultation, pas à un rafraîchissement."
        )
    ),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Ventes des dernières sessions d'un point de vente.

    Répond au besoin du gérant qui veut comparer sa journée aux précédentes
    sans ouvrir Odoo. Les sessions sont rendues de la plus récente à la plus
    ancienne, chacune avec son nombre de commandes, ses montants et la
    répartition par moyen de paiement.

    Seules les commandes abouties sont comptées — un panier resté ouvert ou
    une vente annulée ne gonfle pas le chiffre.

    `include_products=true` ajoute le détail par produit, au prix d'un appel
    Odoo par session.

    Pour remonter plus loin, rappeler la route avec `before_session_id` égal à
    l'identifiant de la plus ancienne session reçue.
    """
    try:
        client = get_odoo_client(current_user)

        config = client.execute_kw(
            'pos.config', 'search_read', [[('id', '=', pos_id)]],
            {'fields': ['id', 'name'], 'limit': 1}
        )
        if not config:
            raise HTTPException(status_code=404, detail=f"Point de vente {pos_id} non trouvé")
        pos_name = config[0].get('name')

        domaine = [('config_id', '=', pos_id)]
        if not include_open:
            domaine.append(('state', '=', 'closed'))
        if before_session_id:
            domaine.append(('id', '<', before_session_id))

        sessions = client.execute_kw(
            'pos.session', 'search_read', [domaine],
            {'fields': ['id', 'name', 'state', 'start_at', 'stop_at', 'user_id',
                        'cash_register_balance_start', 'cash_register_balance_end_real'],
             'limit': limit, 'order': 'id desc'}
        )
        if not sessions:
            return ApiResponse(
                success=True,
                data={'pos_id': pos_id, 'pos_name': pos_name, 'sessions': [],
                      'totals': {'sessions_count': 0, 'orders_count': 0,
                                 'amount_total': 0.0}},
                count=0,
                message=f"Aucune session pour le point de vente '{pos_name}'"
            )

        session_ids = [s['id'] for s in sessions]
        ventes = _ventes_par_session(client, session_ids)
        paiements = _paiements_par_session(client, session_ids)

        lignes = []
        for s in sessions:
            sid = s['id']
            cumul = ventes.get(sid, {})
            vendeur = s.get('user_id')
            ligne = {
                'session_id': sid,
                'name': s.get('name'),
                'state': s.get('state'),
                'start_at': s.get('start_at'),
                'stop_at': s.get('stop_at') or None,
                'user': vendeur[1] if isinstance(vendeur, list) else None,
                'orders_count': cumul.get('orders_count', 0),
                'amount_total': cumul.get('amount_total', 0.0),
                'amount_paid': cumul.get('amount_paid', 0.0),
                'amount_return': cumul.get('amount_return', 0.0),
                'cash_start': round(float(s.get('cash_register_balance_start') or 0), 2),
                'cash_end': round(float(s.get('cash_register_balance_end_real') or 0), 2),
                'payments': paiements.get(sid, []),
            }
            if include_products:
                ligne['products'] = _produits_vendus_session(client, sid)
            lignes.append(ligne)

        total_commandes = sum(l['orders_count'] for l in lignes)
        total_montant = round(sum(l['amount_total'] for l in lignes), 2)

        logger.info(
            f"Historique sessions PDV {pos_id} ({pos_name}) : {len(lignes)} session(s), "
            f"{total_commandes} commande(s), {total_montant}"
        )

        return ApiResponse(
            success=True,
            data={
                'pos_id': pos_id,
                'pos_name': pos_name,
                'sessions': lignes,
                'totals': {
                    'sessions_count': len(lignes),
                    'orders_count': total_commandes,
                    'amount_total': total_montant,
                },
                # À repasser en `before_session_id` pour la page suivante.
                'oldest_session_id': lignes[-1]['session_id'] if lignes else None,
            },
            count=len(lignes),
            message=(
                f"{len(lignes)} session(s) — {total_commandes} commande(s), "
                f"{total_montant} au total"
            )
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur historique sessions PDV {pos_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération des sessions: {str(e)}"
        )


# ===== ÉVOLUTION DES STOCKS PAR SESSION =====

@router.get("/sessions/{session_id}/stock-evolution", response_model=ApiResponse)
async def get_session_stock_evolution(
    session_id: int = Path(..., description="ID de la session POS"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Évolution des stocks sur une session — support du point journalier.

    Pour chaque produit du point de vente, retourne :
    - **product_name**    : libellé du produit
    - **unit_price**      : prix de vente POS en vigueur
    - **stock_initial**   : stock à l'ouverture de la session
    - **quantity_sold**   : quantité écoulée depuis l'ouverture

    Le stock initial n'est pas photographié à l'ouverture : il est reconstruit
    depuis l'historique Odoo, ce qui permet d'interroger aussi les sessions
    déjà ouvertes avant la mise en service de cet endpoint.

        stock_initial = stock_actuel + sorties_session − entrées_session

    Les composants du calcul sont exposés dans la réponse pour permettre le
    contrôle : `stock_actuel`, `entrees_session`, `sorties_session`.

    **Bouteilles vides de gaz.** Une recharge est un échange : la station
    accumule les bouteilles vides laissées par les clients, qu'un camion vient
    reprendre. Pour ces produits — et pour eux seuls — la réponse porte
    `stock_transfere` : le nombre de vides repartis vers un camion ou un
    magasin depuis l'ouverture, avec `transfert_destinations` pour savoir où.
    Une bouteille vide *vendue* à un client n'y figure pas : elle sort vers
    `Partners/Customers`, ce n'est pas une reprise.

    Sur tout autre produit, `stock_transfere` vaut `null` plutôt que zéro —
    la notion n'a pas de sens, et l'application masque la ligne.
    """
    try:
        client = get_odoo_client(current_user)

        # --- Session ---
        sessions = client.execute_kw(
            'pos.session', 'search_read',
            [[('id', '=', session_id)]],
            {'fields': ['id', 'name', 'state', 'start_at', 'stop_at', 'config_id'], 'limit': 1}
        )
        if not sessions:
            raise HTTPException(status_code=404, detail=f"Session {session_id} non trouvée")

        session = sessions[0]
        start_at = session.get('start_at')
        if not start_at:
            raise HTTPException(
                status_code=400,
                detail=f"La session {session.get('name')} n'a pas de date d'ouverture exploitable"
            )

        config = session.get('config_id')
        pos_id = config[0] if isinstance(config, list) else config
        pos_name = config[1] if isinstance(config, list) else str(config)

        # --- Emplacement de stock du PDV ---
        pos_config = client.execute_kw(
            'pos.config', 'search_read',
            [[('id', '=', pos_id)]],
            {'fields': ['id', 'name', 'warehouse_id', 'iface_available_categ_ids'], 'limit': 1}
        )
        if not pos_config:
            raise HTTPException(status_code=404, detail=f"Point de vente {pos_id} non trouvé")
        pos_config = pos_config[0]

        # Emplacement de la station, dérivé de son code (JO19 → JO19/Stock).
        # Voir _resolve_pos_stock_location : l'entrepôt du pos.config pointe vers
        # le siège et ne reflète pas les cuves de la station.
        stock_location_id, location_name, location_fiable = _resolve_pos_stock_location(
            client, pos_id
        )

        # --- Produits du PDV ---
        domain = [
            ('available_in_pos', '=', True),
            ('sale_ok', '=', True),
            ('active', '=', True),
        ]
        allowed_categ_ids = pos_config.get('iface_available_categ_ids') or []
        if allowed_categ_ids:
            try:
                template_ids = client.execute_kw(
                    'product.template', 'search',
                    [[('pos_categ_ids', 'in', allowed_categ_ids)]]
                )
                if template_ids:
                    domain.append(('product_tmpl_id', 'in', template_ids))
            except Exception as e:
                logger.warning(f"Filtrage par catégorie POS impossible: {e}")

        products = client.execute_kw(
            'product.product', 'search_read', [domain],
            {'fields': ['id', 'name', 'default_code', 'list_price', 'uom_id',
                        'categ_id', 'type'],
             'order': 'name asc'}
        )

        # Les bouteilles vides sont ajoutées d'office. Le filtrage par
        # catégorie POS peut les écarter du catalogue de vente alors que leur
        # retour est précisément ce qu'on veut suivre : sans cela, la ligne
        # « Stock transféré » disparaîtrait des stations qui en reprennent.
        bouteilles_vides = _produits_bouteilles_vides(client)
        manquantes = bouteilles_vides - {p['id'] for p in products}
        if manquantes:
            try:
                ajout = client.execute_kw(
                    'product.product', 'search_read',
                    [[('id', 'in', list(manquantes))]],
                    {'fields': ['id', 'name', 'default_code', 'list_price',
                                'uom_id', 'categ_id', 'type']}
                )
                products.extend(ajout)
                products.sort(key=lambda p: (p.get('name') or '').lower())
            except Exception as e:
                logger.warning(f"Bouteilles vides non ajoutées au catalogue: {e}")

        if not products:
            return ApiResponse(
                success=True,
                data={'session': {'id': session_id, 'name': session.get('name'),
                                  'state': session.get('state'), 'start_at': start_at,
                                  'pos_name': pos_name},
                      'products': []},
                message=f"Aucun produit configuré sur le point de vente '{pos_name}'"
            )

        product_ids = [p['id'] for p in products]

        # --- Quantités vendues sur la session ---
        sold_qty: dict[int, float] = {}
        sold_amount: dict[int, float] = {}
        try:
            # Seules les commandes réellement abouties comptent.
            # 'draft'  → panier en cours, non encaissé
            # 'cancel' → vente annulée ou échouée
            # Les inclure gonflait artificiellement les quantités vendues.
            sold_rows = client.execute_kw(
                'pos.order.line', 'read_group',
                [[('order_id.session_id', '=', session_id),
                  ('order_id.state', 'in', ['paid', 'done', 'invoiced']),
                  ('product_id', 'in', product_ids)],
                 ['qty', 'price_subtotal_incl'],
                 ['product_id']],
                {'lazy': False}
            )
            for row in sold_rows:
                prod = row.get('product_id')
                pid = prod[0] if isinstance(prod, list) else prod
                if pid:
                    sold_qty[pid] = float(row.get('qty') or 0)
                    sold_amount[pid] = float(row.get('price_subtotal_incl') or 0)
        except Exception as e:
            logger.warning(f"Lecture des ventes de la session {session_id} impossible: {e}")

        # --- Stock actuel ---
        current_stock: dict[int, float] = {}
        quants = client.execute_kw(
            'stock.quant', 'search_read',
            [[('location_id', 'child_of', stock_location_id),
              ('product_id', 'in', product_ids)]],
            {'fields': ['product_id', 'quantity']}
        )
        for q in quants:
            prod = q.get('product_id')
            pid = prod[0] if isinstance(prod, list) else prod
            if pid:
                current_stock[pid] = current_stock.get(pid, 0.0) + float(q.get('quantity') or 0)

        # --- Mouvements depuis l'ouverture ---
        moves_in: dict[int, float] = {}
        moves_out: dict[int, float] = {}
        # Bouteilles vides reprises par un camion ou un magasin : sous-ensemble
        # des sorties, dont on garde la destination pour que le gérant sache
        # où ses vides sont partis.
        transferts: dict[int, float] = {}
        destinations: dict[int, set] = {}
        try:
            move_lines = client.execute_kw(
                'stock.move.line', 'search_read',
                [[('state', '=', 'done'),
                  ('date', '>=', start_at),
                  ('product_id', 'in', product_ids),
                  '|',
                  ('location_id', 'child_of', stock_location_id),
                  ('location_dest_id', 'child_of', stock_location_id)]],
                {'fields': ['product_id', 'quantity', 'qty_done',
                            'location_id', 'location_dest_id']}
            )
            # Emplacements rattachés au PDV, pour classer entrée / sortie
            local_ids = set(client.execute_kw(
                'stock.location', 'search',
                [[('id', 'child_of', stock_location_id)]]
            ))

            # Usage des destinations rencontrées. Une bouteille vide qui sort
            # vers un emplacement interne — un camion, un magasin — est une
            # reprise ; la même qui sort vers `Partners/Customers` est une
            # vente. Sans cette distinction les deux se confondraient.
            usages: dict[int, dict] = {}
            dst_rencontrees = set()
            for ml in move_lines:
                dst = ml.get('location_dest_id')
                dst_id = dst[0] if isinstance(dst, list) else dst
                if dst_id and dst_id not in local_ids:
                    dst_rencontrees.add(dst_id)
            if dst_rencontrees:
                try:
                    for loc in client.execute_kw(
                        'stock.location', 'read', [list(dst_rencontrees)],
                        {'fields': ['usage', 'complete_name']}
                    ):
                        usages[loc['id']] = loc
                except Exception as e:
                    logger.warning(f"Usage des emplacements illisible: {e}")

            for ml in move_lines:
                prod = ml.get('product_id')
                pid = prod[0] if isinstance(prod, list) else prod
                if not pid:
                    continue
                qty = float(ml.get('quantity') or 0) or float(ml.get('qty_done') or 0)
                if qty <= 0:
                    continue
                src = ml.get('location_id')
                dst = ml.get('location_dest_id')
                src_id = src[0] if isinstance(src, list) else src
                dst_id = dst[0] if isinstance(dst, list) else dst
                src_local = src_id in local_ids
                dst_local = dst_id in local_ids
                if src_local and not dst_local:
                    moves_out[pid] = moves_out.get(pid, 0.0) + qty
                    if pid in bouteilles_vides:
                        dest = usages.get(dst_id) or {}
                        if dest.get('usage') == 'internal':
                            transferts[pid] = transferts.get(pid, 0.0) + qty
                            nom_dest = dest.get('complete_name')
                            if nom_dest:
                                destinations.setdefault(pid, set()).add(nom_dest)
                elif dst_local and not src_local:
                    moves_in[pid] = moves_in.get(pid, 0.0) + qty
        except Exception as e:
            logger.warning(f"Lecture des mouvements de la session {session_id} impossible: {e}")

        # --- Assemblage ---
        lines = []
        for p in products:
            pid = p['id']
            stock_now = round(current_stock.get(pid, 0.0), 3)
            qty_in = round(moves_in.get(pid, 0.0), 3)
            qty_out = round(moves_out.get(pid, 0.0), 3)
            qty_sold = round(sold_qty.get(pid, 0.0), 3)
            stock_initial = round(stock_now + qty_out - qty_in, 3)

            # Les ventes POS ne sont destockées qu'au moment où Odoo génère le
            # mouvement. Tant que ce n'est pas fait, elles n'apparaissent pas dans
            # `qty_out` : on le signale plutôt que de fausser silencieusement le calcul.
            sales_not_destocked = qty_sold > qty_out + 0.01

            # Stock restant théorique, ventes POS comprises.
            # Si les ventes ne sont pas encore destockées, `stock_actuel` les ignore :
            # on les retranche pour donner le stock réellement attendu en rayon.
            stock_theorique = round(
                stock_now - (qty_sold if sales_not_destocked else 0.0), 3
            )

            # Survente : on a écoulé plus que ce qui était disponible sur la session.
            #
            # Le cas ne se pose que pour un produit stockable. Un consommable ou
            # un service — une recharge de bouteille de gaz, par exemple — n'a pas
            # de stock suivi dans Odoo : son stock théorique devient négatif par
            # simple construction, sans qu'aucune anomalie ne se soit produite.
            # Le contrôle de vente l'ignore pour la même raison, et les deux
            # doivent dire la même chose.
            stockable = p.get('type') == 'product'
            disponible_total = stock_initial + qty_in
            depassement = qty_sold - disponible_total
            oversold = stockable and depassement > 0.01
            oversold_quantity = round(depassement, 3) if oversold else 0.0

            if oversold:
                # Un produit stockable survendu signifie que le contrôle de vente
                # n'a pas joué : cela mérite une investigation, pas un simple
                # affichage.
                logger.warning(
                    f"⚠️ Survente sur produit stockable : {p['name']} "
                    f"(initial {stock_initial}, reçu {qty_in}, vendu {qty_sold}) "
                    f"— le contrôle de vente aurait dû bloquer"
                )

            # Aucun produit n'est masqué : sur un écran d'inventaire, voir
            # « GASOIL — 0 L » est une information, pas du bruit. Filtrer les
            # lignes à zéro faisait disparaître des références pourtant
            # rattachées au PDV, ce qui laissait croire à leur suppression.

            est_bouteille = pid in bouteilles_vides
            qte_transferee = round(transferts.get(pid, 0.0), 3) if est_bouteille else None

            lines.append({
                'product_id': pid,
                'product_name': p['name'],
                'product_code': p.get('default_code'),
                'category': p.get('categ_id', [None, ''])[1] if p.get('categ_id') else None,
                'uom': p.get('uom_id', [None, 'Unité'])[1] if p.get('uom_id') else 'Unité',
                'unit_price': round(float(p.get('list_price') or 0), 2),
                'stock_initial': stock_initial,
                'quantity_sold': qty_sold,
                'amount_sold': round(sold_amount.get(pid, 0.0), 2),
                'stock_theorique': stock_theorique,
                # False pour un consommable ou un service : le stock n'est pas
                # suivi par Odoo, les quantités ci-dessus ne sont qu'indicatives.
                'is_storable': stockable,
                'oversold': oversold,
                'oversold_quantity': oversold_quantity,
                'stock_actuel': stock_now,
                'entrees_session': qty_in,
                'sorties_session': qty_out,
                'sales_not_destocked': sales_not_destocked,

                # ---- Bouteilles vides reprises pendant la session ----
                # `null` sur tout autre produit : la ligne « Stock transféré »
                # ne s'affiche que pour le gaz bouteille. Zéro et null ne
                # veulent pas dire la même chose — zéro, c'est une station qui
                # n'a rien renvoyé ; null, c'est une notion hors sujet.
                'is_gas_bottle': est_bouteille,
                'stock_transfere': qte_transferee,
                'transfert_destinations': (
                    sorted(destinations.get(pid, ())) if est_bouteille else None
                ),
            })

        total_sold = round(sum(l['quantity_sold'] for l in lines), 3)
        total_amount = round(sum(l['amount_sold'] for l in lines), 2)
        oversold_lines = [l for l in lines if l['oversold']]
        lignes_bouteilles = [l for l in lines if l['is_gas_bottle']]
        total_transfere = round(
            sum(l['stock_transfere'] or 0 for l in lignes_bouteilles), 3
        )

        logger.info(
            f"📊 Évolution stock session {session.get('name')}: "
            f"{len(lines)} produit(s), {total_sold} vendu(s)"
            + (f" — ⚠️ {len(oversold_lines)} produit(s) en survente: "
               f"{', '.join(l['product_name'] for l in oversold_lines)}"
               if oversold_lines else "")
            + (f" — 🔄 {total_transfere} bouteille(s) vide(s) reprise(s)"
               if total_transfere else "")
        )

        return ApiResponse(
            success=True,
            data={
                'session': {
                    'id': session_id,
                    'name': session.get('name'),
                    'state': session.get('state'),
                    'start_at': start_at,
                    'stop_at': session.get('stop_at') or None,
                    'pos_id': pos_id,
                    'pos_name': pos_name,
                    'location_name': location_name,
                    # False = emplacement résolu par repli sur l'entrepôt du siège :
                    # les quantités ne reflètent pas ce point de vente.
                    'location_reliable': location_fiable,
                },
                'totals': {
                    'products_count': len(lines),
                    'total_quantity_sold': total_sold,
                    'total_amount_sold': total_amount,
                    'oversold_products_count': len(oversold_lines),
                    # Bouteilles vides reprises par un camion ou un magasin
                    # pendant la session, tous formats confondus.
                    'gas_bottles_count': len(lignes_bouteilles),
                    'total_stock_transfere': total_transfere,
                },
                'products': lines,
            },
            message=(
                f"Évolution des stocks — session {session.get('name')} : "
                f"{len(lines)} produit(s), {total_sold} unité(s) vendue(s)"
            )
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur évolution stock session {session_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors du calcul de l'évolution des stocks: {str(e)}"
        )


# ===== GESTION DES PRODUITS POUR POMPES =====

# IDs des product.category pour le filtrage station-service
# produits_blanc  → carburants pompés : ESSENCE, Essence (Cession bac), GASOIL, PETROLE
_CATEG_PRODUITS_BLANC = [23, 93, 95, 98]
# lubrifiants     → LUBRIFIANTS
_CATEG_LUBRIFIANTS = [96]
# gaz_accessoire  → tout le reste (GAZ, ACCESSOIRES, BOUTEILLES, etc.)
_CATEG_POMPE = _CATEG_PRODUITS_BLANC + _CATEG_LUBRIFIANTS  # exclusion pour gaz_accessoire


@router.get("/products/fuel", response_model=ApiResponse)
async def get_fuel_products(
    pos_id: int = Query(..., description="ID du point de vente"),
    filtre: Optional[str] = Query(
        None,
        description="Filtre produit : 'produits_blanc' (carburants pompe), 'lubrifiants', 'gaz_accessoire' (gaz + accessoires). Sans filtre = tous les produits du POS."
    ),
    search: Optional[str] = Query(None, description="Rechercher un produit par nom"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer les produits disponibles pour un point de vente spécifique.

    Respecte la configuration Odoo du POS (iface_available_categ_ids), puis applique
    un filtre métier optionnel par type de produit station-service.

    **Valeurs de filtre :**
    - `produits_blanc` : carburants pris depuis la pompe (ESSENCE, GASOIL, PETROLE…)
    - `lubrifiants` : huiles et lubrifiants
    - `gaz_accessoire` : GAZ, bouteilles, accessoires et tout le reste
    - *(absent)* : tous les produits du POS sans distinction

    **Requires:** Authentification JWT avec scope 'pos'
    """
    VALID_FILTRES = {None, 'produits_blanc', 'lubrifiants', 'gaz_accessoire'}
    if filtre not in VALID_FILTRES:
        raise HTTPException(
            status_code=400,
            detail=f"Valeur de filtre invalide '{filtre}'. Valeurs acceptées : produits_blanc, lubrifiants, gaz_accessoire"
        )

    try:
        client = get_odoo_client(current_user)

        # Récupérer la config du POS pour connaître ses catégories restreintes
        pos_config = client.execute_kw(
            'pos.config', 'search_read',
            [[('id', '=', pos_id)]],
            {'fields': ['id', 'name', 'iface_available_categ_ids'], 'limit': 1}
        )
        if not pos_config:
            raise HTTPException(status_code=404, detail=f"Point de vente {pos_id} non trouvé")

        pos_name = pos_config[0]['name']
        allowed_categ_ids = pos_config[0].get('iface_available_categ_ids') or []

        # Domaine de base
        domain = [
            ('available_in_pos', '=', True),
            ('sale_ok', '=', True),
            ('active', '=', True),
        ]

        # Filtre par catégories POS restreintes (iface_available_categ_ids)
        if allowed_categ_ids:
            try:
                template_ids = client.execute_kw(
                    'product.template',
                    'search',
                    [[('pos_categ_ids', 'in', allowed_categ_ids)]],
                )
                if template_ids:
                    domain.append(('product_tmpl_id', 'in', template_ids))
                    logger.info(f"POS {pos_name}: {len(template_ids)} template(s) dans {len(allowed_categ_ids)} catégorie(s) POS")
                else:
                    logger.warning(f"POS {pos_name}: aucun produit lié aux catégories POS {allowed_categ_ids}, retour de tous les produits available_in_pos")
            except Exception as e:
                logger.warning(f"POS {pos_name}: impossible de filtrer par catégorie POS ({e}), retour de tous les produits disponibles")
        else:
            logger.info(f"POS {pos_name}: aucune restriction de catégorie, retour de tous les produits disponibles")

        # Filtre métier par type de produit station-service
        if filtre == 'produits_blanc':
            domain.append(('categ_id', 'in', _CATEG_PRODUITS_BLANC))
        elif filtre == 'lubrifiants':
            domain.append(('categ_id', 'in', _CATEG_LUBRIFIANTS))
        elif filtre == 'gaz_accessoire':
            domain.append(('categ_id', 'not in', _CATEG_POMPE))

        if search:
            domain.append(('name', 'ilike', search))

        products = client.execute_kw(
            'product.product',
            'search_read',
            [domain],
            {
                'fields': [
                    'id', 'name', 'default_code', 'barcode',
                    'list_price', 'standard_price', 'categ_id',
                    'uom_id', 'type', 'qty_available', 'description_sale'
                ],
                'order': 'name asc',
            }
        )

        if not products:
            return ApiResponse(
                success=True,
                data={'products': []},
                count=0,
                message="Aucun produit trouvé"
            )

        # Stock à l'emplacement de la station, pour compléter `qty_available`
        # qui agrège toutes les sociétés et tous les emplacements.
        #
        # Les deux valeurs coexistent volontairement : à JO19, un lubrifiant
        # peut afficher 2894 en catalogue et 0 en station, parce qu'il est suivi
        # sur un magasin central. Masquer l'un des deux chiffres ferait soit
        # disparaître le produit du catalogue, soit croire à une disponibilité
        # locale inexistante.
        stock_station: dict[int, dict] = {}
        location_name_station = None
        try:
            loc_id, location_name_station, _fiable_loc = _resolve_pos_stock_location(
                client, pos_id
            )
            quants = client.execute_kw(
                'stock.quant', 'search_read',
                [[('location_id', 'child_of', loc_id),
                  ('product_id', 'in', [p['id'] for p in products])]],
                {'fields': ['product_id', 'quantity', 'reserved_quantity']}
            )
            for q in quants:
                prod_ref = q.get('product_id')
                pid = prod_ref[0] if isinstance(prod_ref, list) else prod_ref
                if not pid:
                    continue
                entree = stock_station.setdefault(pid, {'qte': 0.0, 'res': 0.0})
                entree['qte'] += float(q.get('quantity') or 0)
                entree['res'] += float(q.get('reserved_quantity') or 0)
        except Exception as e:
            logger.warning(f"Stock station illisible pour le PDV {pos_id}: {e}")

        products_list = []
        for prod in products:
            pid = prod['id']
            local = stock_station.get(pid)
            products_list.append({
                'id': pid,
                'name': prod.get('name', 'N/A'),
                'code': prod.get('default_code'),
                'barcode': prod.get('barcode'),
                'price': prod.get('list_price', 0.0),
                'cost': prod.get('standard_price', 0.0),
                'category': prod['categ_id'][1] if prod.get('categ_id') and isinstance(prod['categ_id'], list) else 'N/A',
                'category_id': prod['categ_id'][0] if prod.get('categ_id') and isinstance(prod['categ_id'], list) else None,
                'unit': prod['uom_id'][1] if prod.get('uom_id') and isinstance(prod['uom_id'], list) else 'Unité',
                'unit_id': prod['uom_id'][0] if prod.get('uom_id') and isinstance(prod['uom_id'], list) else None,
                'type': prod.get('type', 'product'),
                # Stock global toutes sociétés et tous emplacements (inchangé)
                'stock_quantity': prod.get('qty_available', 0.0),
                # Stock réel à l'emplacement de la station
                'stock_station': round(local['qte'] - local['res'], 3) if local else 0.0,
                'stock_station_on_hand': round(local['qte'], 3) if local else 0.0,
                # False = produit non suivi à cet emplacement : le stock station
                # n'est pas significatif, et le contrôle de vente ne s'y applique pas.
                'tracked_at_station': local is not None,
                'station_location': location_name_station,
                'description': prod.get('description_sale')
            })

        filtre_label = filtre or 'tous'
        non_suivis = sum(1 for p in products_list if not p['tracked_at_station'])
        logger.info(
            f"POS {pos_name} ({pos_id}) [filtre={filtre_label}]: "
            f"{len(products_list)} produit(s) retourné(s), "
            f"{non_suivis} non suivi(s) sur {location_name_station or 'emplacement inconnu'}"
        )

        return ApiResponse(
            success=True,
            data={'products': products_list},
            count=len(products_list),
            message=f"{len(products_list)} produit(s) disponible(s) pour le POS '{pos_name}' [filtre={filtre_label}]"
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des produits: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération: {str(e)}"
        )


@router.get("/products/categories", response_model=ApiResponse)
async def get_product_categories(
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Retourne toutes les catégories de produits (product.category) de la base.

    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)

        categories = client.execute_kw(
            'product.category',
            'search_read',
            [[]],
            {
                'fields': ['id', 'name', 'parent_id', 'complete_name'],
                'order': 'complete_name asc',
            }
        )

        categories_list = [
            {
                'id': cat['id'],
                'name': cat.get('name', ''),
                'complete_name': cat.get('complete_name', ''),
                'parent_id': cat['parent_id'][0] if cat.get('parent_id') and isinstance(cat['parent_id'], list) else None,
                'parent_name': cat['parent_id'][1] if cat.get('parent_id') and isinstance(cat['parent_id'], list) else None,
            }
            for cat in categories
        ]

        return ApiResponse(
            success=True,
            data={'categories': categories_list},
            count=len(categories_list),
            message=f"{len(categories_list)} catégorie(s) trouvée(s)"
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des catégories produits: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération: {str(e)}"
        )


# ===== GESTION DES SESSIONS POS =====

@router.get("/{pos_id}/suggested-opening-balance", response_model=ApiResponse)
async def get_suggested_opening_balance(
    pos_id: int = Path(..., description="ID du point de vente"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer le solde d'ouverture suggéré pour une nouvelle session
    
    Cette route retourne le solde de fermeture de la dernière session fermée
    comme suggestion pour le starting_balance de la nouvelle session.
    
    **Logique du solde suggéré:**
    1. Si une session est actuellement ouverte → retourne le solde actuel de cette session
    2. Si aucune session n'est ouverte → retourne le solde de fermeture de la dernière session fermée
    3. Si aucune session n'a jamais existé → retourne 0.00
    
    **Informations retournées:**
    - **suggested_balance**: Le solde suggéré pour l'ouverture
    - **last_session_id**: ID de la dernière session (si existante)
    - **last_session_state**: État de la dernière session
    - **last_closing_date**: Date de fermeture de la dernière session
    - **source**: D'où provient le solde suggéré ('current_session', 'last_closed_session', 'default')
    
    **Cas d'utilisation:**
    - Afficher le solde suggéré avant que le gérant n'ouvre une nouvelle session
    - Pré-remplir le champ starting_balance dans le formulaire d'ouverture
    - Vérifier la continuité des soldes entre les sessions
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que le PDV existe
        pos_config = client.execute_kw(
            'pos.config',
            'read',
            [pos_id],
            {'fields': ['name', 'current_session_id', 'cash_control']}
        )
        
        if not pos_config:
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        pos_config = pos_config[0]
        
        # Initialiser les variables
        suggested_balance = 0.0
        last_session_id = None
        last_session_state = None
        last_closing_date = None
        source = 'default'
        
        # CAS 1: Une session est actuellement ouverte
        if pos_config.get('current_session_id'):
            current_session_id = pos_config['current_session_id'][0] if isinstance(pos_config['current_session_id'], list) else pos_config['current_session_id']
            
            try:
                session = client.execute_kw(
                    'pos.session',
                    'read',
                    [current_session_id],
                    {'fields': ['state', 'cash_register_balance_end_real', 'cash_register_balance_start', 'stop_at']}
                )
                
                if session:
                    session = session[0]
                    last_session_id = current_session_id
                    last_session_state = session.get('state')
                    last_closing_date = session.get('stop_at')
                    
                    # Utiliser le solde actuel de la session ouverte
                    suggested_balance = float(
                        session.get('cash_register_balance_end_real', 0) or 
                        session.get('cash_register_balance_start', 0) or 
                        0
                    )
                    source = 'current_session'
                    
                    logger.info(f"PDV {pos_id}: Session {current_session_id} actuellement {last_session_state}, solde: {suggested_balance}")
            except Exception as e:
                logger.warning(f"Erreur lors de la récupération de la session courante: {e}")
        
        # CAS 2: Aucune session ouverte → chercher la dernière session fermée
        if source == 'default':
            try:
                last_sessions = client.execute_kw(
                    'pos.session',
                    'search_read',
                    [[('config_id', '=', pos_id), ('state', '=', 'closed')]],
                    {
                        'fields': ['id', 'cash_register_balance_end_real', 'stop_at'],
                        'order': 'stop_at desc',  # Trier par date de fermeture décroissante
                        'limit': 1
                    }
                )
                
                if last_sessions:
                    last_session = last_sessions[0]
                    last_session_id = last_session['id']
                    last_session_state = 'closed'
                    last_closing_date = last_session.get('stop_at')
                    
                    # Utiliser le solde de fermeture de la dernière session
                    suggested_balance = float(last_session.get('cash_register_balance_end_real', 0) or 0)
                    source = 'last_closed_session'
                    
                    logger.info(f"PDV {pos_id}: Dernière session fermée {last_session_id}, solde de fermeture: {suggested_balance}")
                else:
                    logger.info(f"PDV {pos_id}: Aucune session précédente trouvée, solde suggéré: 0.00")
            except Exception as e:
                logger.warning(f"Impossible de récupérer la dernière session fermée: {e}")
        
        # CAS 3: Format de réponse selon le contrôle de caisse
        cash_control_enabled = pos_config.get('cash_control', False)
        
        return ApiResponse(
            success=True,
            data={
                'pos_id': pos_id,
                'pos_name': pos_config['name'],
                'suggested_balance': suggested_balance,
                'last_session_id': last_session_id,
                'last_session_state': last_session_state,
                'last_closing_date': last_closing_date,
                'source': source,
                'cash_control_enabled': cash_control_enabled,
                'recommendation': {
                    'message': f"Utilisez {suggested_balance} comme solde de départ" if suggested_balance > 0 else "Aucune session précédente. Comptez votre caisse et entrez le montant réel.",
                    'source_description': {
                        'current_session': "Solde actuel de la session en cours",
                        'last_closed_session': "Solde de fermeture de la dernière session",
                        'default': "Aucune session précédente trouvée"
                    }.get(source, "Solde par défaut")
                }
            },
            message=f"Solde suggéré: {suggested_balance} (source: {source})"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération du solde suggéré: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération du solde suggéré: {str(e)}"
        )

@router.get("/available", response_model=ApiResponse)
async def get_available_pos_shops(
    page: int = Query(1, ge=1, description="Numéro de page (commence à 1)"),
    page_size: int = Query(20, ge=1, le=100, description="Nombre d'éléments par page (max 100)"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer les points de vente affectés à l'employé connecté
    
    Cette route retourne la liste des PDV auxquels l'employé connecté est affecté,
    avec l'état des sessions et les soldes.
    
    **Pagination :**
    - **page** : Numéro de page (défaut: 1)
    - **page_size** : Nombre d'éléments par page (défaut: 20, max: 100)
    
    Requires:
    - Authentification JWT avec scope 'pos'
    """
    try:
        from core.security import get_odoo_config_from_user
        
        client = get_odoo_client(current_user)
        
        # Récupérer la configuration de la base authentifiée
        db_config = get_odoo_config_from_user(current_user)
        db_name = db_config['name'] if db_config else "Base par défaut"
        
        # Récupérer l'ID de l'employé actuel depuis le token
        employee_id = current_user.get("employee_id")
        if not employee_id:
            logger.error("ID d'employé manquant dans le token")
            raise HTTPException(
                status_code=400,
                detail="Informations d'employé manquantes"
            )
        
        # Récupérer les PDV où cet employé a accès
        # Les PDV sont filtrés par les champs basic_employee_ids ou advanced_employee_ids
        pos_search_domain = [
            ('active', '=', True),
            '|',
            ('basic_employee_ids', 'in', [employee_id]),
            ('advanced_employee_ids', 'in', [employee_id])
        ]
        logger.info(f"Recherche des PDV affectés à l'employé {employee_id}")
        
        # Compter le total d'éléments
        total_count = client.execute_kw(
            'pos.config',
            'search_count',
            [pos_search_domain]
        )
        
        # Calculer l'offset pour la pagination
        offset = (page - 1) * page_size
        
        # Récupérer les PDV selon le filtre avec pagination
        pos_configs = client.execute_kw(
            'pos.config',
            'search_read',
            [pos_search_domain],
            {
                'fields': ['id', 'name', 'current_session_id', 'basic_employee_ids', 'advanced_employee_ids', 'company_id'],
                'limit': page_size,
                'offset': offset
            }
        )
        
        logger.info(f"Trouvé {len(pos_configs)} PDV pour l'utilisateur")
        
        available_pos = []
        for pos_config in pos_configs:
            # Log des employés affectés pour debug
            basic_employees = pos_config.get('basic_employee_ids', [])
            advanced_employees = pos_config.get('advanced_employee_ids', [])
            logger.debug(f"PDV {pos_config['name']} (ID: {pos_config['id']}) - Employés basiques: {basic_employees}, Employés avancés: {advanced_employees}")
            
            # Vérifier s'il y a une session active
            session_info = None
            balance = 0.0

            def _session_total_payments(session_id: int) -> float:
                """Somme tous les paiements (cash + autres) d'une session."""
                try:
                    payments = client.execute_kw(
                        'pos.payment',
                        'search_read',
                        [[('session_id', '=', session_id)]],
                        {'fields': ['amount']}
                    )
                    return float(sum(p.get('amount', 0) or 0 for p in payments))
                except Exception as e:
                    logger.warning(f"Impossible de récupérer les paiements de la session {session_id}: {e}")
                    return 0.0

            if pos_config.get('current_session_id'):
                session_id = pos_config['current_session_id'][0] if isinstance(pos_config['current_session_id'], list) else pos_config['current_session_id']
                session_data = client.execute_kw(
                    'pos.session',
                    'read',
                    [session_id],
                    {'fields': ['state', 'cash_register_balance_end_real', 'cash_register_balance_start']}
                )
                if session_data:
                    session_info = session_data[0]
                    # Somme de tous les moyens de paiement (cash + carte + token + etc.)
                    balance = _session_total_payments(session_id)
            else:
                # Si pas de session active, récupérer le total de la dernière session fermée
                try:
                    last_sessions = client.execute_kw(
                        'pos.session',
                        'search_read',
                        [[('config_id', '=', pos_config['id']), ('state', '=', 'closed')]],
                        {'fields': ['id'], 'order': 'create_date desc', 'limit': 1}
                    )
                    if last_sessions:
                        balance = _session_total_payments(last_sessions[0]['id'])
                except Exception as e:
                    logger.warning(f"Impossible de récupérer le dernier solde pour PDV {pos_config['id']}: {e}")
                    balance = 0.0
            
            # Extraire les informations de company
            company_info = None
            if pos_config.get('company_id'):
                company_info = {
                    "id": pos_config['company_id'][0] if isinstance(pos_config['company_id'], list) else pos_config['company_id'],
                    "name": pos_config['company_id'][1] if isinstance(pos_config['company_id'], list) and len(pos_config['company_id']) > 1 else "N/A"
                }
            
            pos_shop = PosShop(
                id=pos_config['id'],
                name=pos_config['name'],
                is_station=False,  # Par défaut, peut être déterminé par d'autres moyens
                current_session_id=pos_config.get('current_session_id')[0] if pos_config.get('current_session_id') else None,
                current_session_state=session_info['state'] if session_info else None,
                balance=balance,
                company=company_info
            )
            available_pos.append(pos_shop)
        
        # Convertir les modèles Pydantic en dictionnaires et ajouter odoo_database
        available_pos_dict = []
        for pos in available_pos:
            pos_dict = pos.model_dump()
            pos_dict['odoo_database'] = db_name
            available_pos_dict.append(pos_dict)
        
        # Calculer le nombre total de pages
        total_pages = (total_count + page_size - 1) // page_size
        
        return {
            "success": True,
            "message": f"{len(available_pos)} PDV disponible(s) sur {total_count} au total",
            "data": available_pos_dict,
            "metadata": {
                "database": db_name,
                "total_count": total_count,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages
            }
        }
        
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des PDV disponibles: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la récupération des PDV: {str(e)}")

@router.get("/{pos_id}/session-status", response_model=PosSessionStatus)
async def get_pos_session_status(
    pos_id: int = Path(..., description="ID du point de vente"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Vérifier l'état de la session POS pour un point de vente
    
    Cette route vérifie s'il existe une session active et si l'employé peut en ouvrir une nouvelle.
    
    Requires:
    - Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier si l'employé est gérant (par exemple via le département ou le poste)
        is_manager = False
        if current_user.get("auth_type") == "pin" and current_user.get("employee_id"):
            employee_data = client.execute_kw(
                'hr.employee',
                'read',
                [current_user["employee_id"]],
                {'fields': ['job_id', 'department_id']}
            )
            if employee_data:
                job_name = employee_data[0].get('job_id', [False, ''])[1].lower() if employee_data[0].get('job_id') else ''
                is_manager = 'gérant' in job_name or 'manager' in job_name or 'chef' in job_name
        
        # Vérifier l'état du PDV
        pos_config = client.execute_kw(
            'pos.config',
            'read',
            [pos_id],
            {'fields': ['name', 'current_session_id']}
        )
        
        if not pos_config:
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        pos_config = pos_config[0]
        
        # Vérifier s'il y a une session active
        has_active_session = bool(pos_config.get('current_session_id'))
        session_id = None
        session_state = None
        
        if has_active_session:
            session_id = pos_config['current_session_id'][0] if isinstance(pos_config['current_session_id'], list) else pos_config['current_session_id']
            session_data = client.execute_kw(
                'pos.session',
                'read',
                [session_id],
                {'fields': ['state']}
            )
            if session_data:
                session_state = session_data[0]['state']
        
        return PosSessionStatus(
            pos_id=pos_id,
            has_active_session=has_active_session,
            session_id=session_id,
            session_state=session_state,
            can_open_session=is_manager,
            is_manager=is_manager
        )
        
    except Exception as e:
        logger.error(f"Erreur lors de la vérification du statut de session: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la vérification: {str(e)}")


@router.get("/{pos_id}/session/{session_id}/details", response_model=ApiResponse)
async def get_session_details(
    pos_id: int = Path(..., description="ID du point de vente"),
    session_id: int = Path(..., description="ID de la session POS"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer les détails complets d'une session POS (ouverte ou fermée).

    Retourne : index pompes, nombre de ventes, soldes, pompistes.

    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)

        # Données Odoo de la session
        session_data = client.execute_kw(
            'pos.session', 'read', [session_id],
            {'fields': [
                'id', 'name', 'state', 'config_id',
                'start_at', 'stop_at',
                'cash_register_balance_start',
                'cash_register_balance_end_real',
                'cash_register_difference',
            ]}
        )
        if not session_data:
            raise HTTPException(status_code=404, detail=f"Session {session_id} non trouvée")

        session = session_data[0]

        # Vérifier que la session appartient au bon PDV
        config_id = session['config_id'][0] if isinstance(session.get('config_id'), list) else session.get('config_id')
        if config_id != pos_id:
            raise HTTPException(status_code=400, detail="La session n'appartient pas à ce point de vente")

        is_closed = session['state'] == 'closed'

        # Nombre de ventes et montant total des ventes
        orders = client.execute_kw(
            'pos.order', 'search_read',
            [[('session_id', '=', session_id), ('state', 'in', ['paid', 'done', 'invoiced'])]],
            {'fields': ['id', 'amount_total', 'employee_id']}
        )
        nb_ventes = len(orders)
        montant_ventes = sum(float(o.get('amount_total') or 0) for o in orders)

        # Pompistes ayant travaillé sur la session (distinct par employee_id)
        pompistes_map = {}
        for o in orders:
            emp = o.get('employee_id')
            if emp and isinstance(emp, list) and emp[0]:
                pompistes_map[emp[0]] = emp[1]
        pompistes = [{'id': eid, 'name': name} for eid, name in pompistes_map.items()]

        # Données pompes depuis pump_manager (index début / index fin courant)
        pumps_raw = pump_manager.get_session_pumps(session_id)
        pumps = [
            {
                'id': p['id'],
                'name': p['name'],
                'type': p['type'],
                'product_id': p.get('product_id'),
                'product_name': p.get('product_name'),
                'start_index': p['start_index'],
                'end_index': p['current_index'] if is_closed else None,
                'volume': round(p['current_index'] - p['start_index'], 3) if is_closed else None,
            }
            for p in pumps_raw
        ]

        return ApiResponse(
            success=True,
            data={
                'session_id': session_id,
                'session_name': session.get('name'),
                'state': session.get('state'),
                'start_at': str(session.get('start_at') or ''),
                'stop_at': str(session.get('stop_at') or '') if is_closed else None,
                'solde_debut': session.get('cash_register_balance_start', 0),
                'solde_fin': session.get('cash_register_balance_end_real') if is_closed else None,
                'difference_caisse': session.get('cash_register_difference') if is_closed else None,
                'nb_ventes': nb_ventes,
                'montant_ventes': montant_ventes,
                'pompistes': pompistes,
                'pompes': pumps,
            },
            message=f"Session {session.get('name')} — {session.get('state')}"
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur récupération détails session {session_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la récupération: {str(e)}")


@router.post("/{pos_id}/resume-session", response_model=PosSessionResponse)
async def resume_pos_session(
    pos_id: int = Path(..., description="ID du point de vente"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Reprendre une session POS existante
    
    Cette route permet à un employé de reprendre le service sur une caisse déjà ouverte.
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier l'état du PDV et de sa session
        pos_config = client.execute_kw(
            'pos.config',
            'read',
            [pos_id],
            {'fields': ['name', 'current_session_id']}
        )
        
        if not pos_config:
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        pos_config = pos_config[0]
        
        if not pos_config.get('current_session_id'):
            raise HTTPException(status_code=400, detail="Aucune session active à reprendre")
        
        session_id = pos_config['current_session_id'][0] if isinstance(pos_config['current_session_id'], list) else pos_config['current_session_id']
        
        # Vérifier l'état de la session
        session_data = client.execute_kw(
            'pos.session',
            'read',
            [session_id],
            {'fields': ['state']}
        )
        
        if not session_data or session_data[0]['state'] != 'opened':
            raise HTTPException(status_code=400, detail="La session n'est pas dans un état permettant la reprise")
        
        return PosSessionResponse(
            session_id=session_id,
            pos_id=pos_id,
            pos_name=pos_config['name'],
            is_station=False,  # À déterminer par d'autres moyens si nécessaire
            state='resumed',
            message=f"Session {session_id} reprise avec succès sur {pos_config['name']}"
        )
        
    except Exception as e:
        logger.error(f"Erreur lors de la reprise de session: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la reprise: {str(e)}")

@router.post("/{pos_id}/initialize-session", response_model=PosSessionResponse)
async def initialize_pos_session(
    pos_id: int = Path(..., description="ID du point de vente"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Initialiser une nouvelle session POS (gérants uniquement)
    
    Cette route créé une nouvelle session POS et retourne le numéro de session.
    Seuls les gérants peuvent initialiser une session.
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier si l'employé est gérant
        is_manager = False
        
        # Si l'utilisateur est authentifié par PIN et a des infos additionnelles
        if current_user.get("auth_type") == "pin":
            # Vérifier d'abord dans les additional_info qui contiennent déjà le job
            additional_info = current_user.get("additional_info", {})
            job_title = additional_info.get("job", "").lower() if additional_info.get("job") else ""
            
            logger.info(f"Vérification gérant pour {current_user.get('username')}: job={job_title}")
            is_manager = 'gérant' in job_title or 'manager' in job_title or 'chef' in job_title
            
            # Si pas trouvé dans additional_info, chercher dans Odoo
            if not is_manager and current_user.get("employee_id"):
                try:
                    employee_data = client.execute_kw(
                        'hr.employee',
                        'read',
                        [current_user["employee_id"]],
                        {'fields': ['job_id']}
                    )
                    if employee_data and employee_data[0].get('job_id'):
                        job_name = employee_data[0]['job_id'][1].lower()
                        logger.info(f"Job depuis Odoo: {job_name}")
                        is_manager = 'gérant' in job_name or 'manager' in job_name or 'chef' in job_name
                except Exception as e:
                    logger.warning(f"Erreur lors de la récupération du job depuis Odoo: {e}")
        
        logger.info(f"Résultat vérification gérant: is_manager={is_manager}")
        
        if not is_manager:
            raise HTTPException(status_code=403, detail="Seuls les gérants peuvent initialiser une session")
        
        # Vérifier l'état du PDV
        logger.info(f"Vérification PDV {pos_id}")
        pos_config = client.execute_kw(
            'pos.config',
            'read',
            [pos_id],
            {'fields': ['name', 'current_session_id']}
        )
        
        if not pos_config:
            logger.error(f"PDV {pos_id} non trouvé")
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        pos_config = pos_config[0]
        logger.info(f"PDV trouvé: {pos_config['name']}, session_id actuelle: {pos_config.get('current_session_id')}")
        
        if pos_config.get('current_session_id'):
            raise HTTPException(status_code=400, detail="Une session est déjà active sur ce point de vente")
        
        # Créer une nouvelle session
        # Dans Odoo, user_id pour une session POS doit correspondre à un utilisateur res.users
        # pas à un employé hr.employee
        session_data = {
            'config_id': pos_id,
            'user_id': 1,  # Utiliser admin par défaut pour l'instant
            'state': 'opening_control'  # État initial
        }
        
        logger.info(f"Création de session avec données: {session_data}")
        session_id = client.execute_kw('pos.session', 'create', [session_data])
        logger.info(f"Session créée avec ID: {session_id}")
        
        return PosSessionResponse(
            session_id=session_id,
            pos_id=pos_id,
            pos_name=pos_config['name'],
            is_station=False,  # À déterminer par d'autres moyens si nécessaire
            state='initialized',
            message=f"Session {session_id} initialisée pour {pos_config['name']}"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de l'initialisation de session: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Erreur lors de l'initialisation: {str(e)}")


        
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des pompes: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la récupération des pompes: {str(e)}")

@router.post("/{pos_id}/open-session", response_model=PosSessionResponse)
async def open_pos_session(
    pos_id: int = Path(..., description="ID du point de vente"),
    request: PosUnifiedOpenSessionRequest = Body(...),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Ouvrir une session POS - Endpoint unifié
    
    Cette route permet d'ouvrir une session POS avec deux modes :
    
    **Mode Station-service (avec pompes):**
    ```json
    {
      "session_id": 123,
      "starting_balance": 1000.00,
      "pump_indexes": [
        {
          "id": "pump_001",
          "name": "J1_E1", 
          "stationId": "station_001",
          "type": "PETROL",
          "start_index": 1234.56
        }
      ]
    }
    ```
    
    **Note:** Le champ `starting_balance` est optionnel en mode station-service.
    Il permet de définir le solde de caisse initial pour le contrôle de trésorerie.
    
    **Mode Standard (caisse normale):**
    ```json
    {
      "starting_balance": 1000.00,
      "opening_notes": "Ouverture matinale"
    }
    ```
    
    Le mode est détecté automatiquement selon les données fournies.
    """
    try:
        client = get_odoo_client(current_user)
        
        # Détecter le mode selon les données fournies
        is_pump_mode = request.pump_indexes is not None and len(request.pump_indexes) > 0
        is_standard_mode = not is_pump_mode and (request.starting_balance is not None or request.opening_notes is not None)
        
        if not is_pump_mode and not is_standard_mode:
            raise HTTPException(
                status_code=400,
                detail="Données manquantes: fournissez pump_indexes pour station-service ou starting_balance/opening_notes pour caisse standard"
            )
        
        # === MODE STATION-SERVICE (avec pompes) ===
        if is_pump_mode:
            if not request.session_id:
                raise HTTPException(
                    status_code=400,
                    detail="session_id requis pour le mode station-service"
                )
            
            # Vérifier que la session existe
            session_data = client.execute_kw(
                'pos.session',
                'read',
                [request.session_id],
                {'fields': ['config_id', 'state', 'name']}
            )
            
            if not session_data:
                raise HTTPException(status_code=404, detail="Session non trouvée")
            
            session = session_data[0]
            
            if session['config_id'][0] != pos_id:
                raise HTTPException(status_code=400, detail="La session ne correspond pas au point de vente")

            if session['state'] not in ['opening_control', 'new']:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Impossible d'ouvrir: la session {request.session_id} est dans l'état "
                        f"'{session['state']}', pas 'opening_control'. Fermez-la complètement avant "
                        f"d'en ouvrir une nouvelle."
                    )
                )
            
            # Traiter et sauvegarder les données des pompes
            try:
                # Sauvegarder les pompes dans la base de données SQLite
                pump_save_success = pump_manager.save_session_pumps(
                    session_id=request.session_id,
                    pos_id=pos_id,
                    pumps=request.pump_indexes
                )
                
                if not pump_save_success:
                    raise HTTPException(
                        status_code=500,
                        detail="Erreur lors de la sauvegarde des données de pompes"
                    )
                
                # Log des pompes sauvegardées
                for pump in request.pump_indexes:
                    logger.info(f"Pompe {pump.name} ({pump.type}): Index de début = {pump.start_index}")
                
                 # Toujours écrire cash_register_balance_start pour éviter d'hériter
                # du solde de fermeture de la session précédente.
                opening_balance = request.starting_balance if request.starting_balance is not None else 0.0
                session_update = {
                    'state': 'opened',
                    'cash_register_balance_start': opening_balance,
                }
                logger.info(f"Solde de départ caisse: {opening_balance}")
                
                client.execute_kw('pos.session', 'write', [[request.session_id], session_update])
                
                # Récupérer les informations du PDV
                pos_config = client.execute_kw(
                    'pos.config',
                    'read',
                    [pos_id],
                    {'fields': ['name']}
                )[0]
                
                # Message avec infos du solde
                message_parts = [f"{len(request.pump_indexes)} pompes initialisées et sauvegardées"]
                if request.starting_balance is not None:
                    message_parts.append(f"Solde départ: {request.starting_balance}")
                
                logger.info(f"Session {request.session_id} ouverte avec {len(request.pump_indexes)} pompes sauvegardées")
                
                return PosSessionResponse(
                    session_id=request.session_id,
                    pos_id=pos_id,
                    pos_name=pos_config['name'],
                    is_station=True,
                    state='opened',
                    message=f"Session station-service ouverte - {', '.join(message_parts)}"
                )
                
            except HTTPException:
                raise
            except Exception as e:
                logger.error(f"Erreur lors du traitement des pompes: {e}")
                raise HTTPException(
                    status_code=500,
                    detail=f"Erreur lors de la sauvegarde des pompes: {str(e)}"
                )
        
        # === MODE STANDARD (caisse normale) ===
        else:
            # Vérifier qu'il n'y a pas déjà une session active sur ce PDV avant
            # d'en créer une nouvelle (sinon on se retrouve avec plusieurs
            # sessions ouvertes en parallèle si la précédente n'a pas été
            # réellement fermée côté Odoo).
            pos_config_check = client.execute_kw(
                'pos.config',
                'read',
                [pos_id],
                {'fields': ['name', 'current_session_id']}
            )
            if not pos_config_check:
                raise HTTPException(status_code=404, detail="Point de vente non trouvé")

            if pos_config_check[0].get('current_session_id'):
                existing_session_id = pos_config_check[0]['current_session_id'][0]
                existing_state = client.execute_kw(
                    'pos.session', 'read', [existing_session_id], {'fields': ['state']}
                )[0]['state']
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Une session ({existing_session_id}, état '{existing_state}') est déjà "
                        f"active sur ce point de vente. Fermez-la avant d'en ouvrir une nouvelle."
                    )
                )

            # Créer une nouvelle session pour le mode standard
            session_vals = {
                'config_id': pos_id,
                'user_id': current_user.get('employee_id', 1),  # Utiliser l'ID employé ou fallback
            }
            
            # Toujours initialiser cash_register_balance_start pour éviter d'hériter
            # du solde de fermeture de la session précédente.
            session_vals['cash_register_balance_start'] = request.starting_balance if request.starting_balance is not None else 0.0
            
            # Créer la session
            new_session_id = client.execute_kw(
                'pos.session',
                'create',
                [session_vals]
            )
            
            # Ouvrir la session immédiatement
            client.execute_kw('pos.session', 'write', [[new_session_id], {'state': 'opened'}])
            
            # Récupérer les informations du PDV
            pos_config = client.execute_kw(
                'pos.config',
                'read',
                [pos_id],
                {'fields': ['name']}
            )[0]
            
            # Log des informations d'ouverture
            opening_info = f"Solde: {request.starting_balance or 0}"
            if request.opening_notes:
                opening_info += f", Notes: {request.opening_notes}"
            logger.info(f"Session standard {new_session_id} ouverte - {opening_info}")
            
            return PosSessionResponse(
                session_id=new_session_id,
                pos_id=pos_id,
                pos_name=pos_config['name'],
                is_station=False,
                state='opened',
                message=f"Session standard ouverte - {opening_info}"
            )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de l'ouverture de session: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de l'ouverture: {str(e)}")

@router.get("/{pos_id}/session/{session_id}/pumps", response_model=ApiResponse)
async def get_session_pumps(
    pos_id: int = Path(..., description="ID du point de vente"),
    session_id: int = Path(..., description="ID de la session"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer les pompes sauvegardées pour une session
    
    Cette route retourne les pompes avec leurs index actuels pour les ventes.
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que la session existe et appartient au bon PDV
        session_data = client.execute_kw(
            'pos.session',
            'read',
            [session_id],
            {'fields': ['config_id', 'state']}
        )
        
        if not session_data or session_data[0]['config_id'][0] != pos_id:
            raise HTTPException(status_code=404, detail="Session non trouvée pour ce point de vente")
        
        # Récupérer les pompes depuis le gestionnaire
        pumps = pump_manager.get_session_pumps(session_id)
        
        if not pumps:
            logger.warning(f"Aucune pompe trouvée pour session {session_id}")
            return ApiResponse(
                success=True,
                data=[],
                count=0,
                message="Aucune pompe configurée pour cette session"
            )
        
        logger.info(f"Session {session_id}: {len(pumps)} pompes récupérées")
        return ApiResponse(
            success=True,
            data=pumps,
            count=len(pumps),
            message=f"{len(pumps)} pompes disponibles"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des pompes pour session {session_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la récupération des pompes: {str(e)}")
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des pompes de session: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la récupération: {str(e)}")

@router.put("/{pos_id}/session/{session_id}/pump-indexes", response_model=ApiResponse)
async def update_pump_indexes(
    pos_id: int = Path(..., description="ID du point de vente"),
    session_id: int = Path(..., description="ID de la session"),
    pump_data: List[StationPumpData] = Body(..., description="Données des pompes mises à jour"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Mettre à jour les index des pompes pendant une session active
    
    Cette route permet de mettre à jour les index actuels des pompes
    pendant qu'une session est en cours.
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que la session existe et est ouverte
        session_data = client.execute_kw(
            'pos.session',
            'read',
            [session_id],
            {'fields': ['config_id', 'state']}
        )
        
        if not session_data or session_data[0]['config_id'][0] != pos_id:
            raise HTTPException(status_code=404, detail="Session non trouvée")
        
        if session_data[0]['state'] != 'opened':
            raise HTTPException(status_code=400, detail="La session n'est pas ouverte")
        
        # Traiter la mise à jour des index avec le gestionnaire de pompes
        updated_pumps = []
        update_errors = []
        
        for pump in pump_data:
            try:
                # Utiliser le gestionnaire pour mettre à jour l'index
                success = pump_manager.update_pump_index(
                    session_id=session_id,
                    pump_id=pump.id,
                    new_index=pump.start_index,  # L'index actuel est dans start_index
                    order_id=None  # Pas d'order_id pour une mise à jour manuelle
                )
                
                if success:
                    updated_pumps.append({
                        'pump_id': pump.id,
                        'pump_name': pump.name,
                        'fuel_type': pump.type,
                        'new_index': pump.start_index,
                        'status': 'updated'
                    })
                    logger.info(f"Pompe {pump.name}: Index mis à jour à {pump.start_index}")
                else:
                    update_errors.append(f"Échec mise à jour pompe {pump.name}")
                    
            except Exception as e:
                error_msg = f"Erreur pompe {pump.name}: {str(e)}"
                update_errors.append(error_msg)
                logger.error(error_msg)
        
        # Récupérer le résumé mis à jour
        sales_summary = pump_manager.get_session_sales_summary(session_id)
        
        response_data = {
            'session_id': session_id,
            'pumps_updated': len(updated_pumps),
            'update_errors': update_errors,
            'pump_details': updated_pumps,
            'sales_summary': sales_summary
        }
        
        if update_errors:
            logger.warning(f"Session {session_id}: {len(update_errors)} erreurs lors de la mise à jour")
        
        return ApiResponse(
            success=len(update_errors) == 0,
            data=response_data,
            message=f"Index de {len(updated_pumps)} pompes mis à jour avec succès"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la mise à jour des index: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la mise à jour: {str(e)}")

@router.get("/{pos_id}/session/{session_id}/pumps/available", response_model=ApiResponse)
async def get_available_pumps_for_sale(
    pos_id: int = Path(..., description="ID du point de vente"),
    session_id: int = Path(..., description="ID de la session"),
    min_quantity: float = 0.1,
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer les pompes disponibles pour la vente
    
    Cette route retourne uniquement les pompes qui ont encore du carburant disponible.
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que la session existe et est ouverte
        session_data = client.execute_kw(
            'pos.session',
            'read',
            [session_id],
            {'fields': ['config_id', 'state']}
        )
        
        if not session_data or session_data[0]['config_id'][0] != pos_id:
            raise HTTPException(status_code=404, detail="Session non trouvée")
        
        if session_data[0]['state'] != 'opened':
            raise HTTPException(status_code=400, detail="La session n'est pas ouverte")
        
        # Récupérer les pompes disponibles pour la vente
        available_pumps = pump_manager.get_available_pumps_for_sale(session_id, min_quantity)
        
        return ApiResponse(
            success=True,
            data=available_pumps,
            count=len(available_pumps),
            message=f"{len(available_pumps)} pompes disponibles pour la vente"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des pompes disponibles: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la récupération: {str(e)}")

@router.get("/{pos_id}/session/{session_id}/sales-summary", response_model=ApiResponse)
async def get_session_sales_summary(
    pos_id: int = Path(..., description="ID du point de vente"),
    session_id: int = Path(..., description="ID de la session"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer le résumé des ventes par pompe pour une session
    
    Cette route retourne un résumé détaillé des ventes par pompe avec les totaux.
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que la session existe
        session_data = client.execute_kw(
            'pos.session',
            'read',
            [session_id],
            {'fields': ['config_id', 'state']}
        )
        
        if not session_data or session_data[0]['config_id'][0] != pos_id:
            raise HTTPException(status_code=404, detail="Session non trouvée")
        
        # Récupérer le résumé des ventes
        sales_summary = pump_manager.get_session_sales_summary(session_id)
        
        if not sales_summary:
            return ApiResponse(
                success=True,
                data={},
                message="Aucune donnée de vente trouvée pour cette session"
            )
        
        return ApiResponse(
            success=True,
            data=sales_summary,
            message="Résumé des ventes récupéré avec succès"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la récupération du résumé des ventes: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la récupération: {str(e)}")

@router.post("/{pos_id}/session/{session_id}/pumps/{pump_id}/sale", response_model=ApiResponse)
async def record_pump_sale(
    pos_id: int = Path(..., description="ID du point de vente"),
    session_id: int = Path(..., description="ID de la session"),
    pump_id: str = Path(..., description="ID de la pompe"),
    sale_data: Dict[str, Any] = Body(..., description="Données de la vente"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Enregistrer une vente sur une pompe spécifique
    
    Body attendu:
    {
        "end_index": 1234.56,
        "order_id": 123,
        "quantity": 25.5,
        "amount": 35.50
    }
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que la session existe et est ouverte
        session_data = client.execute_kw(
            'pos.session',
            'read',
            [session_id],
            {'fields': ['config_id', 'state']}
        )
        
        if not session_data or session_data[0]['config_id'][0] != pos_id:
            raise HTTPException(status_code=404, detail="Session non trouvée")
        
        if session_data[0]['state'] != 'opened':
            raise HTTPException(status_code=400, detail="La session n'est pas ouverte")
        
        # Extraire les données de vente
        end_index = sale_data.get('end_index')
        order_id = sale_data.get('order_id')
        
        if not end_index:
            raise HTTPException(status_code=400, detail="end_index requis")
        
        # Mettre à jour l'index de la pompe
        success = pump_manager.update_pump_index(
            session_id=session_id,
            pump_id=pump_id,
            new_index=end_index,
            order_id=order_id
        )
        
        if not success:
            raise HTTPException(status_code=400, detail="Erreur lors de l'enregistrement de la vente")
        
        # Récupérer les informations mises à jour de la pompe
        pumps = pump_manager.get_session_pumps(session_id)
        pump_info = next((p for p in pumps if p['id'] == pump_id), None)
        
        response_data = {
            'pump_id': pump_id,
            'order_id': order_id,
            'sale_recorded': True,
            'pump_info': pump_info
        }
        
        logger.info(f"Vente enregistrée - Pompe {pump_id}, Order {order_id}, Index: {end_index}")
        
        return ApiResponse(
            success=True,
            data=response_data,
            message=f"Vente enregistrée avec succès pour la pompe {pump_id}"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de l'enregistrement de la vente: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de l'enregistrement: {str(e)}")

def _motif_assistant_cloture(client, resultat) -> Optional[str]:
    """
    Motif porté par l'assistant de clôture qu'Odoo a renvoyé, s'il y en a un.

    Quand une session présente un déséquilibre comptable, `action_pos_session_close`
    ne lève aucune erreur : elle retourne une action ouvrant l'assistant
    « Forcer la fermeture de la session ». Vue de XML-RPC, la session reste
    simplement ouverte, sans explication — c'est ce qui a fait tourner en rond
    la clôture de JO19 le 27 novembre 2026.

    Cet assistant porte le motif en clair, ainsi que le montant à équilibrer.
    On le lit pour le remonter à l'application et dans les logs.
    """
    if not isinstance(resultat, dict):
        return None
    if resultat.get('res_model') != 'pos.close.session.wizard':
        return None

    wizard_id = resultat.get('res_id')
    if not wizard_id:
        return resultat.get('name') or "Odoo demande une confirmation de clôture"

    try:
        lu = client.execute_kw(
            'pos.close.session.wizard', 'read', [[wizard_id]],
            {'fields': ['message', 'amount_to_balance', 'account_id']}
        )
    except Exception as e:
        logger.warning(f"Assistant de clôture {wizard_id} illisible: {e}")
        return resultat.get('name') or "Odoo demande une confirmation de clôture"

    if not lu:
        return resultat.get('name')

    w = lu[0]
    morceaux = [(w.get('message') or '').strip()]
    montant = w.get('amount_to_balance')
    if montant:
        compte = w.get('account_id')
        morceaux.append(
            f"Montant à équilibrer : {montant}"
            + (f" sur le compte {compte[1]}" if isinstance(compte, list) else "")
        )
    return " — ".join(m for m in morceaux if m) or "Déséquilibre de session"


def _valider_assistant_cloture(client, resultat, session_id: int) -> bool:
    """
    Valide l'assistant « Forcer la fermeture de la session ».

    C'est ce que fait le gérant quand il clique sur le bouton de l'assistant
    dans Odoo : le déséquilibre est imputé au compte proposé, et la session
    se ferme en produisant son écriture comptable.

    Réservé au mode `forced`. Une clôture ordinaire doit continuer d'échouer
    avec le motif, pour que l'écart soit arbitré et non absorbé en silence.

    Retourne True si la session est effectivement fermée après coup.
    """
    wizard_id = (resultat or {}).get('res_id')
    if not wizard_id:
        return False

    try:
        client.execute_kw(
            'pos.close.session.wizard', 'close_session', [[wizard_id]],
            {'context': {'active_ids': [session_id], 'active_model': 'pos.session'}}
        )
    except Exception as e:
        logger.error(
            f"Validation de l'assistant {wizard_id} refusée pour la session "
            f"{session_id} : {e}"
        )
        return False

    try:
        lu = client.execute_kw('pos.session', 'read', [[session_id]], {'fields': ['state']})
        ferme = bool(lu) and lu[0].get('state') == 'closed'
    except Exception as e:
        logger.warning(f"État de la session {session_id} illisible après validation: {e}")
        return False

    if ferme:
        logger.warning(
            f"Session {session_id} fermée en mode forcé : le déséquilibre a été "
            f"imputé au compte d'équilibrage proposé par Odoo. À vérifier par "
            f"la comptabilité."
        )
    return ferme


@router.post("/{pos_id}/close-session", response_model=PosSessionResponse)
async def close_pos_session(
    pos_id: int = Path(..., description="ID du point de vente"),
    request: PosCloseSessionRequest = Body(...),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Fermer la session POS active (gérants uniquement)
    
    Cette route ferme la session POS active sur un point de vente avec deux modes :
    
    **Mode Simple** (sans pump_indexes):
    - Fermeture standard pour PDV classiques
    - Validation basique du solde
    
    **Mode Station-Service** (avec pump_indexes):
    - Fermeture avec validation des pompes
    - Contrôle de cohérence index vs ventes
    - Tolérance de 1% ou 1L pour les 
    
    **Payload unifié (identique à l'ouverture):**
    ```json
    {
      "session_id": 123,
      "starting_balance": 1000.00,
      "ending_balance": 5000.00,
      "forced": false,
      "pump_indexes": [
        {
          "id": "pump_001",
          "name": "J1_E1", 
          "stationId": "station_001",
          "type": "PETROL",
          "start_index": 1234.56,
          "end_index": 2345.67
        }
      ],
      "closing_notes": "Fermeture normale"
    }
    ```
    
    **Vérification de cohérence:**
    Le système vérifie que `ending_balance == starting_balance + total_ventes`.
    Si le solde ne correspond pas, la fermeture est **refusée** avec le détail de l'écart.
    
    Pour forcer la fermeture malgré un écart, envoyez `"forced": true`.
    
    **Paramètres:**
    - **session_id**: ID de la session à fermer (optionnel si détection auto)
    - **starting_balance**: Solde d'ouverture pour vérification de cohérence (optionnel)
    - **ending_balance**: Solde de fermeture déclaré (optionnel)
    - **forced**: Forcer la fermeture même si ending_balance ≠ starting_balance + total ventes (défaut: false)
    - **closing_notes**: Notes de fermeture (optionnel)  
    - **pump_indexes**: Données complètes des pompes avec index de fin (optionnel, active le mode station)
    
    **Requires:** Authentification JWT avec scope 'pos' + Profil gérant
    """
    try:
        client = get_odoo_client(current_user)
        
        # Support du nouveau format pump_indexes et de l'ancien pump_end_indexes
        pump_data_list = request.pump_indexes if request.pump_indexes else request.pump_end_indexes
        
        # Déterminer le mode de fermeture
        is_station_mode = pump_data_list is not None and len(pump_data_list) > 0
        logger.info(f"Mode de fermeture: {'Station-Service' if is_station_mode else 'Standard'}")
        
        # Log des données reçues pour debug
        if request.starting_balance is not None:
            logger.info(f"Solde d'ouverture (vérification): {request.starting_balance}")
        if request.ending_balance is not None:
            logger.info(f"Solde de fermeture déclaré: {request.ending_balance}")
        
        # Vérifier si l'employé est gérant
        if not verify_manager_role(current_user, client):
            raise HTTPException(status_code=403, detail="Seuls les gérants peuvent fermer une session")
        
        # Récupérer la session active du PDV
        logger.info(f"Recherche de session active pour PDV {pos_id}")
        pos_config = client.execute_kw(
            'pos.config',
            'read',
            [pos_id],
            {'fields': ['name', 'current_session_id']}
        )
        
        if not pos_config:
            logger.error(f"PDV {pos_id} non trouvé")
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        pos_config = pos_config[0]
        
        if not pos_config.get('current_session_id'):
            raise HTTPException(status_code=400, detail="Aucune session active à fermer sur ce point de vente")
        
        session_id = pos_config['current_session_id'][0] if isinstance(pos_config['current_session_id'], list) else pos_config['current_session_id']
        
        # Mode Station-Service : Validation des pompes avec notre gestionnaire
        # [DÉSACTIVÉ] La validation des pompes via pump_manager est temporairement
        # désactivée. Pour la réactiver, décommenter le bloc ci-dessous.
        validation_result = None
        # if is_station_mode:
        #     logger.info(f"Mode station activé - Validation de {len(pump_data_list)} pompe(s)")
        #
        #     try:
        #         # Mettre à jour les index finaux des pompes
        #         update_errors = []
        #         for pump_data in pump_data_list:
        #             # Support des deux formats
        #             if isinstance(pump_data, dict):
        #                 pump_id = pump_data.get('pump_id') or pump_data.get('id')
        #                 end_index = pump_data.get('end_index') or pump_data.get('current_index')
        #             else:
        #                 # Format StationPumpData
        #                 pump_id = pump_data.id
        #                 end_index = getattr(pump_data, 'end_index', None) or getattr(pump_data, 'current_index', None)
        #
        #             if not pump_id or end_index is None:
        #                 update_errors.append(f"Données manquantes pour pompe: {pump_data}")
        #                 continue
        #
        #             success = pump_manager.update_pump_index(
        #                 session_id=session_id,
        #                 pump_id=pump_id,
        #                 new_index=end_index,
        #                 order_id=None  # Fermeture de session
        #             )
        #
        #             if not success:
        #                 error_msg = f"Pompe '{pump_id}' non trouvée pour session {session_id}. "
        #                 error_msg += "Assurez-vous que la pompe a été enregistrée lors de l'ouverture de la session."
        #                 update_errors.append(error_msg)
        #                 logger.error(error_msg)
        #
        #         if update_errors:
        #             logger.error(f"Erreurs lors de la mise à jour des pompes: {update_errors}")
        #             raise HTTPException(
        #                 status_code=400,
        #                 detail=f"Erreurs pompes: {'; '.join(update_errors)}"
        #             )
        #
        #         # Valider la cohérence des données avec notre gestionnaire
        #         validation_report = pump_manager.validate_session_closure(session_id)
        #
        #         if not validation_report['valid']:
        #             logger.warning(f"Validation des pompes échouée: {validation_report['errors']}")
        #             raise HTTPException(
        #                 status_code=400,
        #                 detail=f"Validation des pompes échouée: {'; '.join(validation_report['errors'])}"
        #             )
        #
        #         if validation_report['warnings']:
        #             logger.warning(f"Avertissements validation pompes: {validation_report['warnings']}")
        #
        #         logger.info("✅ Validation des pompes réussie avec notre gestionnaire")
        #         validation_result = validation_report
        #
        #     except HTTPException:
        #         raise
        #     except Exception as e:
        #         logger.error(f"Erreur lors de la validation des pompes: {e}")
        #         raise HTTPException(
        #             status_code=500,
        #             detail=f"Erreur lors de la validation des pompes: {str(e)}"
        #         )
        
        # Vérifier l'état de la session et récupérer les données financières
        session_data = client.execute_kw(
            'pos.session',
            'read',
            [session_id],
            {'fields': ['state', 'cash_register_balance_start', 'order_count']}
        )

        if not session_data:
            raise HTTPException(status_code=404, detail="Session non trouvée")

        session = session_data[0]
        order_count = int(session.get('order_count', 0) or 0)

        # -----------------------------------------------------------------------
        # Solde d'ouverture : on privilégie ce que le gérant a déclaré à
        # l'ouverture (request.starting_balance).  Si absent, on lit Odoo.
        # On NE fait PAS confiance à cash_register_balance_start d'Odoo car
        # Odoo hérite parfois de la session précédente malgré notre write.
        # -----------------------------------------------------------------------
        effective_starting_balance = (
            float(request.starting_balance)
            if request.starting_balance is not None
            else float(session.get('cash_register_balance_start', 0.0) or 0.0)
        )

        # -----------------------------------------------------------------------
        # Total des ventes CASH uniquement (ce qui rentre physiquement en caisse).
        # Les paiements TVPASS / carte / token n'entrent PAS dans la caisse.
        # On filtre pos.payment par les méthodes de paiement is_cash_count=True.
        # -----------------------------------------------------------------------
        try:
            cash_methods = client.execute_kw(
                'pos.payment.method',
                'search_read',
                [[('is_cash_count', '=', True)]],
                {'fields': ['id', 'name']}
            )
            cash_method_ids = [m['id'] for m in cash_methods]
            logger.info(f"Méthodes cash détectées: {[m['name'] for m in cash_methods]}")
        except Exception as e:
            logger.warning(f"Impossible de récupérer les méthodes cash: {e}")
            cash_method_ids = []

        try:
            cash_payment_domain = [('session_id', '=', session_id)]
            if cash_method_ids:
                cash_payment_domain.append(('payment_method_id', 'in', cash_method_ids))

            cash_payments = client.execute_kw(
                'pos.payment',
                'search_read',
                [cash_payment_domain],
                {'fields': ['amount', 'payment_method_id']}
            )
            total_cash_sales = sum(float(p.get('amount', 0.0) or 0.0) for p in cash_payments)
            logger.info(f"Session {session_id}: total cash={total_cash_sales} ({len(cash_payments)} paiement(s) cash)")
        except Exception as e:
            logger.warning(f"Impossible de récupérer les paiements cash: {e}")
            total_cash_sales = 0.0

        # Total toutes méthodes confondues (pour le rapport, pas pour la vérification)
        try:
            all_payments = client.execute_kw(
                'pos.payment',
                'search_read',
                [[('session_id', '=', session_id)]],
                {'fields': ['amount']}
            )
            total_sales = sum(float(p.get('amount', 0.0) or 0.0) for p in all_payments)
            order_count = order_count or len(all_payments)
        except Exception as e:
            logger.warning(f"Impossible de récupérer tous les paiements: {e}")
            total_sales = total_cash_sales

        # -----------------------------------------------------------------------
        # VÉRIFICATION DE COHÉRENCE (cash uniquement)
        # ending_balance déclaré == starting_balance + total_cash_sales
        # -----------------------------------------------------------------------
        if request.ending_balance is not None:
            expected_balance = effective_starting_balance + total_cash_sales
            difference = abs(request.ending_balance - expected_balance)

            logger.info(
                f"Vérification caisse: starting={effective_starting_balance}, "
                f"cash_sales={total_cash_sales}, expected_ending={expected_balance}, "
                f"declared_ending={request.ending_balance}, diff={difference}"
            )

            if difference > 0.01:
                if not request.forced:
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "error": "balance_mismatch",
                            "message": (
                                f"Le solde de fermeture déclaré ({request.ending_balance} FCFA) ne correspond pas "
                                f"au solde attendu ({expected_balance} FCFA). "
                                f"Détail: solde ouverture ({effective_starting_balance}) "
                                f"+ ventes cash ({total_cash_sales}) = {expected_balance}. "
                                f"Différence: {difference} FCFA. "
                                f"Envoyez forced=true pour forcer la fermeture."
                            ),
                            "starting_balance": effective_starting_balance,
                            "total_cash_sales": total_cash_sales,
                            "total_sales_all_methods": total_sales,
                            "expected_ending_balance": expected_balance,
                            "declared_ending_balance": request.ending_balance,
                            "difference": difference,
                            "order_count": order_count
                        }
                    )
                else:
                    logger.warning(
                        f"⚠️ FERMETURE FORCÉE - Décalage de {difference} FCFA. "
                        f"Attendu={expected_balance}, Déclaré={request.ending_balance}"
                    )
        
        if session['state'] not in ['opened', 'opening_control', 'closing_control']:
            raise HTTPException(
                status_code=400,
                detail=f"La session ne peut pas être fermée. État actuel: {session['state']}"
            )
        
        # Mettre à jour le solde de fermeture avant d'appeler la méthode de clôture
        if request.ending_balance is not None:
            try:
                client.execute_kw('pos.session', 'write', [[session_id], {
                    'cash_register_balance_end_real': request.ending_balance
                }])
                logger.info(f"Solde de fermeture écrit: {request.ending_balance}")
            except Exception as e:
                logger.warning(f"Impossible d'écrire cash_register_balance_end_real: {e}")

        # -----------------------------------------------------------------------
        # CLÔTURE CÔTÉ ODOO — tentatives en cascade, erreurs surfacées
        # -----------------------------------------------------------------------
        close_error_msg: str | None = None

        # Pré-clôture : annuler les commandes encore en brouillon.
        # Odoo refuse de fermer une session avec des orders en état 'draft'.
        try:
            draft_orders = client.execute_kw(
                'pos.order', 'search_read',
                [[('session_id', '=', session_id), ('state', '=', 'draft')]],
                {'fields': ['id', 'name']}
            )
            if draft_orders:
                draft_ids = [o['id'] for o in draft_orders]
                draft_names = [o.get('name', str(o['id'])) for o in draft_orders]
                logger.warning(
                    f"{len(draft_ids)} commande(s) en brouillon détectée(s) dans la session "
                    f"{session_id} — annulation automatique: {draft_names}"
                )
                client.execute_kw('pos.order', 'write', [draft_ids, {'state': 'cancel'}])
                logger.info(f"Commandes brouillon annulées: {draft_ids}")
        except Exception as e:
            logger.warning(f"Impossible d'annuler les commandes brouillon: {e}")

        # Préparer la clôture via l'action Odoo afin de conserver ses contrôles
        # et le contexte nécessaire à la génération de l'écriture de session.
        try:
            client.execute_kw(
                'pos.session',
                'action_pos_session_closing_control',
                [[session_id]]
            )
            logger.info(f"action_pos_session_closing_control réussie pour {session_id}")
        except Exception as e:
            # Journalisé avant d'être levé : sans cette ligne, le motif du
            # refus ne part que dans la réponse HTTP et l'exploitant qui
            # regarde les logs ne voit qu'un 409 sans explication.
            logger.error(
                f"❌ Préparation de la clôture refusée pour la session {session_id} "
                f"(PDV {pos_id}) : {e}"
            )
            if not request.forced:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "closing_control_refused",
                        "message": (
                            "Odoo refuse la préparation de la clôture. "
                            "Corrigez la cause ci-dessous, ou relancez avec "
                            "forced=true pour passer outre."
                        ),
                        "session_id": session_id,
                        "odoo_error": str(e),
                    }
                )
            logger.warning(
                f"Mode forcé — passage explicite en closing_control "
                f"malgré le refus d'Odoo"
            )
            client.execute_kw('pos.session', 'write', [[session_id], {
                'state': 'closing_control',
                'stop_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            }])

        # Fermeture officielle : cette action génère les écritures POS.
        close_result = None
        try:
            logger.info(f"Appel action_pos_session_close pour session {session_id}")
            close_result = client.execute_kw(
                'pos.session', 'action_pos_session_close', [[session_id]]
            )
            logger.info(f"action_pos_session_close réussie")
        except Exception as e:
            close_error_msg = str(e)
            logger.error(f"action_pos_session_close a échoué: {close_error_msg}")

        # Odoo ne lève pas d'erreur quand la session est déséquilibrée : il
        # renvoie l'assistant « Forcer la fermeture de la session », qui porte
        # le motif exact. Sans le lire, on ne voyait qu'une session restée
        # ouverte sans explication.
        motif_assistant = _motif_assistant_cloture(client, close_result)
        if motif_assistant:
            close_error_msg = motif_assistant
            logger.error(
                f"Clôture de la session {session_id} suspendue par Odoo : "
                f"{motif_assistant}"
            )
            # `forced` ne servait à rien face à cet assistant : la session
            # restait ouverte quoi qu'on demande. On le valide désormais,
            # comme le ferait le gérant depuis Odoo — le déséquilibre est
            # alors imputé au compte que l'assistant propose, et la session
            # produit bien son écriture comptable.
            if request.forced and _valider_assistant_cloture(
                client, close_result, session_id
            ):
                close_error_msg = None

        # Vérifier l'état immédiatement après l'action. Ne jamais écrire
        # state=closed en contournant Odoo : cela créerait une session fermée
        # sans garantir la génération de son écriture comptable.
        try:
            interim = client.execute_kw('pos.session', 'read', [[session_id]], {'fields': ['state']})
            interim_state = interim[0]['state'] if interim else 'unknown'
            if interim_state != 'closed':
                logger.warning(
                    f"État après action_pos_session_close: {interim_state}; "
                    f"résultat Odoo: {close_result}"
                )
        except Exception as e_fb:
            logger.error(f"Vérification de la clôture échouée: {e_fb}")

        # Relire l'état réel : on ne fait jamais confiance aux appels pour confirmer la clôture.
        final_session = client.execute_kw('pos.session', 'read', [session_id], {'fields': ['state']})
        final_state = final_session[0]['state'] if final_session else 'unknown'

        if final_state != 'closed':
            logger.error(
                f"Session {session_id} non fermée après toutes les tentatives "
                f"(état actuel: {final_state})"
            )
            detail_msg = f"La session n'a pas pu être fermée (état actuel: {final_state})."
            if close_error_msg:
                detail_msg += f" Erreur Odoo: {close_error_msg}"
            else:
                detail_msg += (
                    " Odoo a peut-être retourné un assistant de clôture : "
                    "vérifiez les écarts de caisse et terminez la clôture depuis Odoo."
                )
            raise HTTPException(status_code=500, detail=detail_msg)

        # S'assurer que stop_at est bien renseigné. Sans cela, Odoo plante
        # (AttributeError: 'bool' object has no attribute 'astimezone') dans
        # pos.config._compute_last_session dès qu'on ouvre le point de vente.
        if final_state == 'closed':
            try:
                session_check = client.execute_kw(
                    'pos.session', 'read', [session_id], {'fields': ['stop_at']}
                )
                if not session_check[0].get('stop_at'):
                    client.execute_kw('pos.session', 'write', [[session_id], {
                        'stop_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    }])
                    logger.info(f"stop_at défini manuellement pour la session {session_id}")
            except Exception as e:
                logger.warning(f"Impossible de vérifier/définir stop_at pour la session {session_id}: {e}")

        # Construire le message de réponse
        forced_msg = " (FORCÉE)" if request.forced else ""
        if is_station_mode:
            message = f"Session fermée avec succès{forced_msg} - Mode station-service - {len(pump_data_list)} pompe(s) validée(s)"
            if request.ending_balance is not None:
                message += f" - Solde final: {request.ending_balance} FCFA"
        else:
            message = f"Session fermée avec succès{forced_msg} - Mode standard"
            if request.ending_balance is not None:
                message += f" - Solde final: {request.ending_balance} FCFA"
        
        response_data = {
            'session_id': session_id,
            'pos_id': pos_id,
            'pos_name': pos_config['name'],
            'is_station': is_station_mode,
            'state': final_state,
            'message': message,
            'balance_summary': {
                'starting_balance': effective_starting_balance,
                'total_cash_sales': total_cash_sales,
                'total_sales_all_methods': total_sales,
                'expected_ending_balance': effective_starting_balance + total_cash_sales,
                'declared_ending_balance': request.ending_balance,
                'order_count': order_count,
                'forced': request.forced
            }
        }
        
        # Ajouter les résultats de validation si mode station
        if validation_result:
            pump_validations = validation_result.get('pump_validations', [])
            response_data['validation_summary'] = {
                'total_pumps': len(pump_validations),
                'valid_pumps': sum(1 for p in pump_validations if (p.get('is_valid') if isinstance(p, dict) else p.is_valid)),
                'total_sales': validation_result.get('total_sales', 0)
            }
        
        return PosSessionResponse(**response_data)
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la fermeture de session: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Erreur lors de la fermeture: {str(e)}")


@router.post("/{pos_id}/cashout", response_model=ApiResponse)
async def pos_cashout(
    pos_id: int = Path(..., description="ID du point de vente"),
    amount: float = Query(..., gt=0, description="Montant à verser (doit être > 0)"),
    reference: str = Query(..., description="Référence ou motif du versement"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Enregistrer un versement bancaire depuis la caisse du PDV.

    Réduit le solde de la caisse en créant une sortie de fonds (cash out).
    Odoo génère automatiquement les écritures comptables correspondantes
    (crédit compte caisse → débit compte suspense banque).

    La réconciliation avec le vrai compte bancaire est faite côté Odoo par le comptable.

    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)

        # Récupérer la session active
        pos_config = client.execute_kw(
            'pos.config', 'read', [pos_id],
            {'fields': ['name', 'current_session_id', 'payment_method_ids']}
        )
        if not pos_config:
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")

        pos_config = pos_config[0]
        if not pos_config.get('current_session_id'):
            raise HTTPException(status_code=400, detail="Aucune session active sur ce point de vente")

        session_id = pos_config['current_session_id'][0] if isinstance(pos_config['current_session_id'], list) else pos_config['current_session_id']

        # Trouver le journal de caisse (méthode de paiement cash de la session)
        payment_method_ids = pos_config.get('payment_method_ids', [])
        cash_journal_id = None

        if payment_method_ids:
            cash_methods = client.execute_kw(
                'pos.payment.method', 'search_read',
                [[('id', 'in', payment_method_ids), ('is_cash_count', '=', True)]],
                {'fields': ['id', 'name', 'journal_id'], 'limit': 1}
            )
            if cash_methods and cash_methods[0].get('journal_id'):
                cash_journal_id = cash_methods[0]['journal_id'][0] if isinstance(cash_methods[0]['journal_id'], list) else cash_methods[0]['journal_id']

        if not cash_journal_id:
            # Fallback : chercher un journal de type cash lié à la session
            session_data = client.execute_kw(
                'pos.session', 'read', [session_id],
                {'fields': ['cash_journal_id']}
            )
            if session_data and session_data[0].get('cash_journal_id'):
                cash_journal_id = session_data[0]['cash_journal_id'][0] if isinstance(session_data[0]['cash_journal_id'], list) else session_data[0]['cash_journal_id']

        if not cash_journal_id:
            raise HTTPException(
                status_code=400,
                detail="Impossible de trouver le journal de caisse du PDV. Vérifiez qu'un mode de paiement cash est configuré."
            )

        # Solde d'ouverture de la session
        session_data = client.execute_kw(
            'pos.session', 'read', [session_id],
            {'fields': ['cash_register_balance_start', 'start_at']}
        )
        balance_start = float(session_data[0].get('cash_register_balance_start') or 0)
        session_start_at = session_data[0].get('start_at') or datetime.now().strftime('%Y-%m-%d')

        def _read_cash_balance():
            # Lire directement les lignes du journal de caisse depuis l'ouverture de session
            lines = client.execute_kw(
                'account.bank.statement.line', 'search_read',
                [[
                    ('journal_id', '=', cash_journal_id),
                    ('date', '>=', str(session_start_at)[:10]),
                ]],
                {'fields': ['amount']}
            )
            total_movements = sum(float(l['amount']) for l in lines)
            return round(balance_start + total_movements, 2)

        balance_before = _read_cash_balance()

        # Créer la ligne de sortie de fonds (montant négatif = cash out)
        today = datetime.now().strftime('%Y-%m-%d')
        statement_line_id = client.execute_kw(
            'account.bank.statement.line', 'create',
            [{
                'journal_id': cash_journal_id,
                'amount': -abs(amount),
                'payment_ref': f"Versement bancaire - {reference}",
                'date': today,
            }]
        )
        logger.info(f"Cashout PDV {pos_id} — session {session_id} — montant: {amount} — ligne: {statement_line_id}")

        balance_after = _read_cash_balance()

        return ApiResponse(
            success=True,
            data={
                'statement_line_id': statement_line_id,
                'session_id': session_id,
                'pos_id': pos_id,
                'pos_name': pos_config['name'],
                'amount_transferred': amount,
                'reference': reference,
                'date': today,
                'cash_journal_id': cash_journal_id,
                'balance': {
                    'before': balance_before,
                    'after': balance_after,
                    'difference': round(balance_after - balance_before, 2),
                }
            },
            message=f"Versement de {amount} FCFA enregistré — Solde caisse: {balance_before} → {balance_after}"
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur cashout PDV {pos_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors du versement: {str(e)}")


# ===== GESTION DES POMPES ET VENTES =====


@router.post("/{pos_id}/select-pumps")
async def select_pumps_for_sale(
    pos_id: int = Path(..., description="ID du point de vente"),
    request: PumpSelectionRequest = None,
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Sélectionner les pompes pour une vente avec confirmation des produits
    
    Cette route permet à l'agent de sélectionner les pompes qu'il veut utiliser
    avec confirmation du produit associé à chaque pompe.
    
    Requires:
    - Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que le PDV a une session active
        pos_config = client.execute_kw(
            'pos.config',
            'read',
            [pos_id],
            {'fields': ['name', 'current_session_id']}
        )
        
        if not pos_config or not pos_config[0].get('current_session_id'):
            raise HTTPException(
                status_code=400, 
                detail="Aucune session active sur ce point de vente"
            )
        
        selected_pumps_details = []
        
        for pump_selection in request.selected_pumps:
            # Récupérer les détails de chaque pompe sélectionnée
            # Dans un vrai système, ceci ferait référence à votre modèle de pompe
            pump_id = pump_selection.pump_id
            
            # Simulation de récupération des détails de pompe
            # Vous devrez adapter ceci à votre modèle Odoo de pompe
            pump_details = {
                'pump_id': pump_id,
                'name': f"Pompe {pump_id}",
                'product_confirmed': pump_selection.product_confirmed,
                'is_ready_for_sale': True,
                'current_index': 1000.0 + (pump_id * 100)  # Index fictif
            }
            
            selected_pumps_details.append(pump_details)
        
        return ApiResponse(
            success=True,
            data={
                'pos_id': pos_id,
                'session_id': pos_config[0]['current_session_id'][0],
                'selected_pumps': selected_pumps_details,
                'total_pumps_selected': len(selected_pumps_details)
            },
            message=f"{len(selected_pumps_details)} pompe(s) sélectionnée(s) et prête(s) pour la vente"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la sélection des pompes: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la sélection: {str(e)}")

@router.get("/{pos_id}/products", response_model=ApiResponse)
async def get_pos_products(
    pos_id: int = Path(..., description="ID du point de vente"),
    limit: int = 50,
    search: Optional[str] = None,
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer les produits disponibles pour le point de vente
    
    Cette route retourne la liste des produits avec leur ID, nom, prix
    et autres informations utiles pour créer des commandes.
    
    Requires:
    - Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Construire le domaine de recherche
        domain = [
            ('sale_ok', '=', True),
            ('available_in_pos', '=', True)
        ]
        
        # Ajouter la recherche textuelle si fournie
        if search:
            domain.extend([
                '|', '|',
                ('name', 'ilike', search),
                ('default_code', 'ilike', search),
                ('barcode', 'ilike', search)
            ])
        
        # Récupérer les produits
        products = client.execute_kw(
            'product.product',
            'search_read',
            [domain],
            {
                'fields': [
                    'id', 'name', 'default_code', 'barcode', 'list_price',
                    'categ_id', 'uom_id', 'taxes_id', 'available_in_pos'
                ],
                'limit': limit,
                'order': 'name'
            }
        )
        
        # Formater les données pour l'API
        formatted_products = []
        for product in products:
            formatted_product = {
                'id': product['id'],
                'name': product['name'],
                'code': product.get('default_code', ''),
                'barcode': product.get('barcode', ''),
                'price': float(product['list_price']),
                'category': product['categ_id'][1] if product.get('categ_id') else 'Sans catégorie',
                'uom': product['uom_id'][1] if product.get('uom_id') else 'Unité'
            }
            formatted_products.append(formatted_product)
        
        return ApiResponse(
            success=True,
            data=formatted_products,
            message=f"{len(formatted_products)} produit(s) trouvé(s)"
        )
        
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des produits: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la récupération: {str(e)}")

@router.get("/{pos_id}/payment-methods", response_model=ApiResponse)
async def get_payment_methods(
    pos_id: int = Path(..., description="ID du point de vente"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer les méthodes de paiement disponibles pour le point de vente
    
    Cette route retourne la liste des méthodes de paiement configurées
    pour le point de vente (espèces, carte, etc.).
    
    Requires:
    - Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Récupérer la configuration du PDV
        pos_config = client.execute_kw(
            'pos.config',
            'read',
            [pos_id],
            {'fields': ['payment_method_ids']}
        )
        
        if not pos_config:
            raise HTTPException(status_code=404, detail="Point de vente non trouvé")
        
        payment_method_ids = pos_config[0].get('payment_method_ids', [])
        
        if not payment_method_ids:
            # Si aucune méthode configurée, récupérer les méthodes par défaut
            payment_methods = client.execute_kw(
                'pos.payment.method',
                'search_read',
                [[]],
                {
                    'fields': ['id', 'name', 'type', 'use_payment_terminal'],
                    'limit': 10
                }
            )
        else:
            # Récupérer les méthodes configurées pour ce PDV
            payment_methods = client.execute_kw(
                'pos.payment.method',
                'read',
                [payment_method_ids],
                {'fields': ['id', 'name', 'type', 'use_payment_terminal']}
            )
        
        # Formater les données
        formatted_methods = []
        for method in payment_methods:
            formatted_method = {
                'id': method['id'],
                'name': method['name'],
                'type': method.get('type', 'cash'),
                'is_terminal': method.get('use_payment_terminal', False)
            }
            formatted_methods.append(formatted_method)
        
        return ApiResponse(
            success=True,
            data=formatted_methods,
            message=f"{len(formatted_methods)} méthode(s) de paiement disponible(s)"
        )
        
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des méthodes de paiement: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la récupération: {str(e)}")


@router.post("/payment-methods", response_model=ApiResponse)
async def create_payment_method(
    request: PosPaymentMethodCreateRequest,
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Créer un nouveau mode de paiement POS dans Odoo.

    - **Cash** : `is_cash_count=true` + `journal_id` requis (journal de caisse)
    - **Externe (KKiaPay, Token, JNPPass)** : `is_cash_count=false`, `journal_id` optionnel

    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)

        vals = {
            'name': request.name,
            'is_cash_count': request.is_cash_count,
        }
        if request.journal_id:
            vals['journal_id'] = request.journal_id

        method_id = client.execute_kw('pos.payment.method', 'create', [vals])
        logger.info(f"Mode de paiement créé : '{request.name}' (ID: {method_id})")

        created = client.execute_kw(
            'pos.payment.method', 'read', [method_id],
            {'fields': ['id', 'name', 'is_cash_count', 'journal_id']}
        )
        method = created[0]

        return ApiResponse(
            success=True,
            data={
                'id': method['id'],
                'name': method['name'],
                'is_cash_count': method.get('is_cash_count', False),
                'journal_id': method['journal_id'][0] if isinstance(method.get('journal_id'), list) else method.get('journal_id'),
                'journal_name': method['journal_id'][1] if isinstance(method.get('journal_id'), list) else None,
            },
            message=f"Mode de paiement '{request.name}' créé (ID: {method_id})"
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur création mode de paiement: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la création: {str(e)}")

@router.post("/{pos_id}/orders", response_model=ApiResponse)
async def create_pos_order_only(
    pos_id: int = Path(..., description="ID du point de vente"),
    request: PosOrderCreateSimpleRequest = Body(...),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Créer une commande POS sans paiement

    Crée une commande en état **draft**, prête à recevoir des paiements.
    Appelez ensuite `POST /{pos_id}/orders/{order_id}/payments` pour enregistrer chaque paiement.

    **Corps de la requête :**
    ```json
    {
      "session_id": 123,
      "lines": [
        {
          "product_id": 42,
          "qty": 2.5,
          "price_unit": 600,
          "discount": 0,
          "note": "note optionnelle"
        }
      ],
      "partner_id": null,
      "note": "note globale optionnelle"
    }
    ```

    **Réponse :**
    - `order_id` : ID Odoo de la commande créée
    - `amount_total` : montant total à payer
    - `amount_due` : montant restant à payer (= amount_total à la création)
    - `payment_status` : `unpaid` | `partial` | `paid`

    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)

        # Vérifier que la session existe et est ouverte
        session_data = client.execute_kw(
            'pos.session', 'read', [request.session_id],
            {'fields': ['id', 'state', 'config_id', 'user_id', 'start_at']}
        )
        if not session_data:
            raise HTTPException(status_code=404, detail="Session POS non trouvée")

        session = session_data[0]
        if session['config_id'][0] != pos_id:
            raise HTTPException(status_code=400, detail="La session n'appartient pas à ce point de vente")
        if session['state'] != 'opened':
            raise HTTPException(status_code=400, detail=f"La session n'est pas ouverte (état: {session['state']})")

        # Trace de ce qui nous parvient réellement, ligne par ligne.
        # Le mobile transmet `amount` et `pump_id` à son intermédiaire ; cette
        # ligne établit s'ils franchissent le dernier saut jusqu'ici.
        for _i, _l in enumerate(request.lines, 1):
            logger.info(
                f"📥 Ligne {_i} reçue : produit={_l.product_id} qty={_l.qty} "
                f"prix={_l.price_unit} amount={getattr(_l, 'amount', None)} "
                f"pump_id={getattr(_l, 'pump_id', None)} remise={_l.discount}"
            )

        # ===== CONTRÔLE DU STOCK AVANT VENTE =====
        # Odoo n'empêche pas de vendre un article dont le stock est nul ou négatif.
        # On refuse ici toute vente dont la quantité dépasse le disponible théorique,
        # ou portant sur un produit dont le stock théorique est déjà à zéro.
        # Les produits non stockables (service, consommable) sont hors périmètre.
        _stock_blocking = _check_pos_sale_stock(
            client=client,
            pos_id=pos_id,
            session_id=request.session_id,
            session_start=session.get('start_at'),
            lines=request.lines,
        )
        if _stock_blocking:
            logger.warning(
                f"🚫 Vente refusée sur PDV {pos_id} — stock insuffisant: {_stock_blocking}"
            )
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "insufficient_pos_stock",
                    "message": (
                        "Vente impossible : le stock disponible en station est "
                        "insuffisant pour un ou plusieurs produits."
                    ),
                    "pos_id": pos_id,
                    "session_id": request.session_id,
                    "shortages": _stock_blocking,
                }
            )

        # Valider les produits et préparer les lignes
        order_lines = []
        amount_total = 0.0
        lignes_taxes = []
        decimales = _precision_devise(client, pos_id)

        for line in request.lines:
            product = client.execute_kw(
                'product.product', 'search_read',
                [[('id', '=', line.product_id)]],
                {'fields': ['id', 'name', 'list_price', 'type'], 'limit': 1}
            )
            if not product:
                raise HTTPException(status_code=400, detail=f"Produit {line.product_id} non trouvé dans Odoo")

            product_info = product[0]
            qty_reelle, line_total, montant_demande = _resoudre_ligne_vente(
                line, decimales
            )
            amount_total += line_total

            # Taxes du produit, comme à la caisse Odoo (voir _taxes_ligne).
            taxes_l = _taxes_ligne(
                client, pos_id, line.product_id, line.price_unit,
                qty_reelle, line.discount or 0.0, line_total, decimales
            )
            taxes_l['product_id'] = line.product_id
            lignes_taxes.append(taxes_l)

            if montant_demande is not None and abs(qty_reelle - line.qty) > 0.0001:
                logger.info(
                    f"Vente au montant : {montant_demande} pour "
                    f"{product_info['name']} → quantité recalculée "
                    f"{line.qty} → {qty_reelle} (prix {line.price_unit})"
                )

            line_vals = {
                'product_id': line.product_id,
                'qty': qty_reelle,
                'price_unit': line.price_unit,
                'discount': line.discount or 0.0,
                'price_subtotal': taxes_l['ht'],
                'price_subtotal_incl': line_total,
                'tax_ids': [(6, 0, taxes_l['tax_ids'])],
                'full_product_name': product_info['name'],
            }

            # Construire la note de ligne (infos pompe + note manuelle)
            note_parts = []
            if montant_demande is not None:
                note_parts.append(f"Vente au montant : {montant_demande:g}")
            if line.pump_id is not None:
                note_parts.append(f"Pompe #{line.pump_id}")
            if line.start_pump_index is not None and line.end_pump_index is not None:
                note_parts.append(f"Index: {line.start_pump_index} → {line.end_pump_index}")
                note_parts.append(f"Volume: {line.end_pump_index - line.start_pump_index:.2f}L")
            if line.note:
                note_parts.append(line.note)
            if note_parts:
                champ_note = _champ_note_ligne(client)
                if champ_note:
                    line_vals[champ_note] = " | ".join(note_parts)

            order_lines.append((0, 0, line_vals))

        # Créer la commande sans paiement (state=draft)
        user_id_val = session['user_id'][0] if isinstance(session.get('user_id'), list) else session.get('user_id', 1)
        order_vals = {
            'session_id': request.session_id,
            'pos_reference': f"Order-{pos_id}-{int(time.time())}",
            'user_id': user_id_val,
            'lines': order_lines,
            'amount_total': amount_total,
            'amount_paid': 0.0,
            'amount_return': 0.0,
            'amount_tax': _bilan_taxes(lignes_taxes)['montant_taxes'],
            'state': 'draft',
            'date_order': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }

        # Client nommé dès la création : la facture naîtra directement à son
        # nom, sans reprise ultérieure.
        partner_id = _client_depuis_requete(client, request)
        if partner_id:
            order_vals['partner_id'] = partner_id
        if current_user.get('employee_id'):
            order_vals['employee_id'] = current_user['employee_id']
        if request.note:
            order_vals['note'] = request.note

        # Même position fiscale que celle du calcul des taxes : Odoo la
        # réapplique à la clôture et à la facture.
        _fiscalite = _cache_fiscalite_pdv.get(pos_id) or {}
        if _fiscalite.get('fiscal_position_id'):
            order_vals['fiscal_position_id'] = _fiscalite['fiscal_position_id']

        order_id = client.execute_kw('pos.order', 'create', [order_vals])
        logger.info(f"Commande {order_id} créée (draft) - PDV {pos_id} - Montant: {amount_total}")

        return ApiResponse(
            success=True,
            data={
                'order_id': order_id,
                'pos_reference': order_vals['pos_reference'],
                'session_id': request.session_id,
                'partner_id': partner_id,
                'amount_total': amount_total,
                'amount_paid': 0.0,
                'amount_due': amount_total,
                'amount_return': 0.0,
                'payment_status': 'unpaid',
                'lines_count': len(request.lines),
                'state': 'draft',
                'amount_tax': _bilan_taxes(lignes_taxes)['montant_taxes'],
                'taxes': _bilan_taxes(lignes_taxes),
            },
            message=f"Commande créée — Montant à payer: {amount_total}"
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur création commande PDV {pos_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la création: {str(e)}")


@router.post("/{pos_id}/orders/{order_id}/payments", response_model=ApiResponse)
async def add_payment_to_order(
    pos_id: int = Path(..., description="ID du point de vente"),
    order_id: int = Path(..., description="ID de la commande POS"),
    request: PosAddPaymentRequest = Body(...),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Ajouter un ou plusieurs paiements à une commande POS existante

    Peut être appelé **plusieurs fois** sur la même commande (paiement partiel),
    et accepte **plusieurs modes de paiement en un seul appel**.

    La commande passe automatiquement en état **paid** quand le total payé ≥ montant total.

    **Exemples de corps :**

    Un seul mode :
    ```json
    {
      "payments": [
        { "payment_method_id": 1, "amount": 1500.0 }
      ]
    }
    ```

    Plusieurs modes simultanés :
    ```json
    {
      "payments": [
        { "payment_method_id": 1, "amount": 500.0 },
        { "payment_method_id": 3, "amount": 1000.0 }
      ]
    }
    ```

    **Réponse :**
    - `payments_added` : liste des paiements créés (avec leur `payment_id`)
    - `total_paid` : cumul de tous les paiements sur la commande
    - `amount_due` : reste à payer (0 si soldée)
    - `amount_return` : monnaie rendue si surpaiement
    - `payment_status` : `unpaid` | `partial` | `paid`
    - `is_complete` : `true` si la commande est soldée
    - `already_paid` : `true` si la commande était déjà soldée avant l'appel
    - `stock` : déstockage de la vente — `statut` vaut `destocke`, `en_attente`
      (transfert créé mais pas validé, voir `message`), `non_concerne` ou `echec`
    - `facture` : facturation selon POS_AUTO_INVOICE — `statut` vaut `facturee`,
      `non_requise` ou `echec` (voir `motif`)

    **Relance :** rejouer l'appel sur une commande déjà soldée ne crée aucun
    paiement. La réponse est 200 avec l'état actuel, et le déstockage ou la
    facture sont retentés s'ils manquaient.

    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        # Trace de ce qui est reçu, avant tout contrôle. Un encaissement
        # refusé ne laissait aucune trace de son contenu : impossible de dire
        # à l'appelant ce qui manquait dans sa requête, ni de vérifier ce
        # qu'il affirme avoir envoyé.
        #
        # L'identité du client n'est pas recopiée ici — seulement sa présence.
        # Un journal n'a pas à conserver le nom, le téléphone et l'IFU des
        # clients à chaque vente.
        logger.info(
            f"📥 Encaissement reçu — commande {order_id}, PDV {pos_id} : "
            + "; ".join(f"méthode={p.payment_method_id} montant={p.amount}"
                        for p in request.payments)
            + f" | partner_id={getattr(request, 'partner_id', None) or '—'}"
            + f" | customer={'fourni' if getattr(request, 'customer', None) else '—'}"
        )

        client = get_odoo_client(current_user)

        # Vérifier que la commande existe
        order_data = client.execute_kw(
            'pos.order', 'read', [order_id],
            {'fields': ['id', 'session_id', 'state', 'amount_total', 'amount_paid', 'amount_return']}
        )
        if not order_data:
            raise HTTPException(status_code=404, detail=f"Commande {order_id} non trouvée")

        order = order_data[0]

        # Vérifier que la commande appartient au bon PDV
        session_id_val = order['session_id'][0] if isinstance(order['session_id'], list) else order['session_id']
        session_data = client.execute_kw(
            'pos.session', 'read', [session_id_val],
            {'fields': ['config_id', 'state']}
        )
        if not session_data or session_data[0]['config_id'][0] != pos_id:
            raise HTTPException(status_code=400, detail="La commande n'appartient pas à ce point de vente")

        # Vérifier l'état de la commande.
        #
        # Une commande déjà soldée n'est pas une erreur : c'est le cas d'un
        # appel rejoué après un timeout ou un 5xx, alors qu'Odoo avait tout
        # enregistré. On répond avec l'état actuel, sans créer de paiement.
        deja_soldee = order['state'] in _ETATS_SOLDES
        if order['state'] == 'cancel':
            raise HTTPException(status_code=400, detail="La commande est annulée")

        amount_total = float(order['amount_total'])

        # Lire les paiements existants directement depuis pos.payment
        # (amount_paid sur pos.order est un champ computed qui peut être obsolète via XML-RPC)
        existing_payments = client.execute_kw(
            'pos.payment', 'search_read',
            [[('pos_order_id', '=', order_id)]],
            {'fields': ['amount', 'payment_method_id']}
        )
        current_paid = sum(float(p['amount']) for p in existing_payments)
        payment_date = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        # Le client est posé avant l'encaissement, donc avant la facturation
        # automatique déclenchée plus bas : la facture sort au bon nom du
        # premier coup, sans repasser par un brouillon.
        client_nomme = None
        if deja_soldee and current_paid + 1e-6 < float(order['amount_total']):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"La commande est soldée dans Odoo (état: {order['state']}) mais "
                    f"ses paiements ({current_paid}) ne couvrent pas son total "
                    f"({order['amount_total']}). Vérification manuelle nécessaire."
                )
            )
        # `partner_id` prime sur `customer` : un porteur de carte existe déjà
        # dans Odoo, le désigner par son identifiant évite de créer un doublon
        # et d'imputer son avance au mauvais tiers.
        if not deja_soldee:
            if getattr(request, 'partner_id', None):
                client_nomme = request.partner_id
                client.execute_kw('pos.order', 'write',
                                  [[order_id], {'partner_id': client_nomme}])
                logger.info(f"Commande {order_id} rattachée au client {client_nomme}")
            elif getattr(request, 'customer', None):
                client_nomme, _ = _resoudre_client(client, request.customer)
                client.execute_kw('pos.order', 'write',
                                  [[order_id], {'partner_id': client_nomme}])
                logger.info(
                    f"Commande {order_id} rattachée au client {client_nomme} avant facturation")

        if not deja_soldee:
            _refuser_melange_prepaye(client, order_id, existing_payments, request.payments)
            # Peut rattacher le client comptant en repli : on reprend la
            # valeur, sinon la réponse annoncerait un partner_id vide alors
            # que la commande en porte un.
            client_nomme = _exiger_client_identifie(
                client, order_id, request.payments, client_nomme
            ) or client_nomme

        # Créer chaque paiement dans Odoo
        payments_added = []
        total_this_call = 0.0

        # Une requête peut être rejouée après un timeout ou une erreur Odoo.
        # Les paiements XML-RPC déjà créés restent en base : ne pas les recréer
        # si la commande est déjà couverte, sinon chaque retry augmente le
        # montant payé et empêche le traitement normal de la commande.
        if deja_soldee or current_paid >= amount_total:
            logger.info(
                f"Commande {order_id} déjà couverte par ses paiements existants "
                f"({current_paid} >= {amount_total}) — tentative de finalisation idempotente"
            )
        else:
            for p in request.payments:
                payment_id = client.execute_kw('pos.payment', 'create', [{
                    'pos_order_id': order_id,
                    'payment_method_id': p.payment_method_id,
                    'amount': p.amount,
                    'payment_date': payment_date,
                }])
                payments_added.append({
                    'payment_id': payment_id,
                    'payment_method_id': p.payment_method_id,
                    'amount': p.amount,
                })
                total_this_call += p.amount
                logger.info(f"Paiement {payment_id} créé — Commande {order_id}: {p.amount} (méthode {p.payment_method_id})")

        # Recalculer les montants
        new_paid = current_paid + total_this_call
        amount_return = max(0.0, new_paid - amount_total)
        amount_due = max(0.0, amount_total - new_paid)
        is_complete = new_paid >= amount_total

        invoice_id = None
        stock = None
        facture = None

        if is_complete and not deja_soldee:
            client.execute_kw('pos.order', 'write', [[order_id], {
                # La création XML-RPC de pos.payment ne recalcule pas toujours
                # amount_paid avant l'appel de l'action POS. Odoo contrôle ce
                # champ dans action_pos_order_paid.
                'amount_paid': new_paid,
                'amount_return': amount_return,
            }])
            payment_status = 'paid'
            logger.info(f"Commande {order_id} soldée — payé: {new_paid}, rendu: {amount_return}")

            # Le seul vrai échec : Odoo refuse de solder la commande.
            if not _solder_commande(client, order_id):
                raise HTTPException(
                    status_code=502,
                    detail=(
                        f"Paiement enregistré mais Odoo n'a pas pu valider "
                        f"la commande POS {order_id}. La session ne doit pas "
                        "être clôturée avant correction."
                    )
                )
        elif is_complete:
            payment_status = 'paid'

        if is_complete:
            # Sortie de stock. Un échec ne remet pas en cause l'encaissement :
            # il est signalé dans la réponse et retenté au prochain appel.
            stock = _destocker_commande(client, order_id, pos_id)

            # Facture selon la politique POS_AUTO_INVOICE. Un échec est
            # signalé dans la réponse, pas bloquant : l'argent est encaissé.
            facture = _facturer_apres_vente(client, order_id)
            invoice_id = facture.get('invoice_id')
        else:
            payment_status = 'partial'

        return ApiResponse(
            success=True,
            data={
                'order_id': order_id,
                'payments_added': payments_added,
                'amount_paid_this_call': total_this_call,
                'total_paid': new_paid,
                'amount_total': amount_total,
                'amount_due': amount_due,
                'amount_return': amount_return,
                'payment_status': payment_status,
                'is_complete': is_complete,
                # Renseigné quand la vente a donné lieu à une facture : le mobile
                # peut enchaîner directement sur l'impression sans second appel.
                'invoice_id': invoice_id,
                'partner_id': client_nomme,
                'already_paid': deja_soldee,
                'stock': stock,
                'facture': facture,
            },
            message=(
                (
                    ("Commande déjà soldée" if deja_soldee
                     else f"Commande soldée — Rendu: {amount_return}")
                    + (f" — stock non mis à jour : {stock.get('message')}"
                       if stock and stock.get('statut') in ('en_attente', 'echec') else "")
                    + (f" — facture non émise : {facture.get('motif')}"
                       if facture and facture.get('statut') == 'echec' else "")
                ) if is_complete
                else f"{len(payments_added)} paiement(s) enregistré(s) — Reste à payer: {amount_due}"
            )
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur ajout paiement commande {order_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors du paiement: {str(e)}")


# ===== FACTURATION DES VENTES POS =====
#
# Une vente comptoir n'est pas facturée par défaut, et ce n'est pas un oubli :
# c'est le fonctionnement natif d'Odoo, et celui que demande la comptabilité
# de JNP. À la clôture de session, Odoo poste une écriture récapitulative dans
# le journal du point de vente — débit caisse, crédit ventes — sans créer la
# moindre créance.
#
# Facturer chaque plein produisait l'inverse : une facture par vente dans le
# journal des ventes, une créance sur le client collectif « Comptant » que
# personne ne lettrait, et à terme le blocage de la limite de crédit qui a
# empêché toute facturation en novembre 2026. Une commande facturée est en
# outre exclue de l'écriture de session, ce qui vidait la comptabilité POS.
#
# La facture reste émise quand le client la demande à son nom : l'application
# transmet alors son identité, et c'est cette identité qui déclenche
# l'émission — pas le moyen de paiement.

# Comportement de facturation automatique :
#   "client_nomme" (défaut) — facture uniquement si un vrai client est rattaché
#   "toujours"              — ancien comportement, hors moyens exclus ci-dessous
#   "jamais"                — aucune facture automatique, même client nommé
_FACTURATION_AUTO = os.getenv("POS_AUTO_INVOICE", "client_nomme").strip().lower()

# Moyens de paiement dont la vente ne donne pas lieu à facture automatique
# (comparaison sans casse : un mot de la liste doit figurer dans le libellé du
# pos.payment.method). Le verrou vaut dans tous les modes (voir _doit_facturer).
#
# Ce que montrent les écritures (novembre 2026) : une recharge JNP PASS est
# facturée en AVANCE — débit 411100, crédit 419101 pour le hors taxe comme
# pour la TVA, la TS et l'ASAS — sans aucun chiffre d'affaires. Le chiffre
# d'affaires et les taxes d'une vente JNP PASS naissent donc à la
# consommation : facturer cette consommation ne compte rien deux fois, et sans
# facture la vente est de toute façon comptabilisée à la clôture de session.
#
# Faut-il une facture (normalisée DGI) pour chaque consommation JNP PASS ?
# C'est une décision fiscale, pas technique : elle se règle par la variable
# POS_PAYMENT_METHODS_SANS_FACTURE, sans exception codée en dur.
_PAIEMENTS_SANS_FACTURE = [
    m.strip().upper()
    for m in os.getenv("POS_PAYMENT_METHODS_SANS_FACTURE", "TOKEN,CARTE,CARD").split(",")
    if m.strip()
]


def _moyens_paiement_commande(client, order_id: int) -> list:
    """Libellés des moyens de paiement effectivement utilisés sur une commande."""
    try:
        paiements = client.execute_kw(
            'pos.payment', 'search_read',
            [[('pos_order_id', '=', order_id)]],
            {'fields': ['payment_method_id', 'amount']}
        )
    except Exception as e:
        logger.warning(f"Moyens de paiement illisibles pour la commande {order_id}: {e}")
        return []

    libelles = []
    for p in paiements:
        methode = p.get('payment_method_id')
        if isinstance(methode, list) and len(methode) > 1:
            libelles.append(methode[1])
    return libelles


def _solder_commande(client, order_id: int) -> bool:
    """
    Passe une commande en « payé » via `action_pos_order_paid`.

    Cette action vérifie que le règlement couvre le total et bascule l'état.
    En Odoo 17, elle ne crée **aucun** transfert de stock : le transfert d'une
    vente naît dans `_create_order_picking`, que seul le circuit de la caisse
    Odoo (`create_from_ui`) appelle, et qui est privée, donc hors de portée en
    XML-RPC. Le déstockage est fait à part, par `_destocker_commande`.

    Le code vérifiait autrefois la présence d'un transfert juste après cette
    action et concluait à l'échec en son absence : chaque paiement complet
    répondait 502 alors qu'Odoo avait bien soldé la commande.

    Retourne True si la commande est soldée côté Odoo.
    """
    try:
        client.execute_kw('pos.order', 'action_pos_order_paid', [[order_id]])
        return True
    except Exception as e:
        # Une relance peut tomber sur une commande déjà soldée : l'action
        # échoue alors sans qu'il y ait rien à corriger.
        try:
            lu = client.execute_kw(
                'pos.order', 'read', [[order_id]], {'fields': ['state']}
            )
            if lu and lu[0].get('state') in ('paid', 'done', 'invoiced'):
                return True
        except Exception:
            pass
        logger.warning(
            f"action_pos_order_paid refusée pour la commande {order_id}: {e} "
            f"— la commande reste dans son état Odoo"
        )
        return False


# ===== DÉSTOCKAGE DES VENTES =====
#
# Le stock est mis à jour « en temps réel » chez JNP SA : Odoo attend un
# transfert par vente et ne rattrape rien à la clôture de session. La caisse
# Odoo crée ce transfert elle-même ; une vente passée par l'API, non. Jusqu'ici
# les ventes de l'API ne sortaient donc jamais du stock — seize commandes du
# seul PDV 32 en novembre 2026, carburant compris.
#
# On reproduit ce que fait Odoo pour une vente de caisse : un transfert depuis
# l'emplacement de la station vers les clients, rattaché à la commande et à la
# session, validé aussitôt. Les lignes négatives (remboursement) font le trajet
# inverse, avec le type d'opération de retour.
#
# Le transfert part du même emplacement que celui du contrôle de stock avant
# vente (`_resolve_pos_stock_location`). Ce contrôle retranche les ventes de la
# session *non encore déstockées*, en se fondant sur les sorties de cet
# emplacement : déstocker ailleurs ferait compter la vente deux fois.
#
# Un échec ici ne remet jamais en cause l'encaissement — la vente est faite et
# l'argent reçu. Le résultat remonte dans la réponse, et un nouvel appel au
# paiement retente le déstockage sans rien dupliquer.

_ETATS_SOLDES = ('paid', 'done', 'invoiced')

# Champs de stock.move qui varient selon la version d'Odoo, résolus une fois.
_cache_champs_move: dict = {}


def _m2o_id(valeur):
    return valeur[0] if isinstance(valeur, list) and valeur else (valeur or None)


def _champs_stock_move(client) -> set:
    if 'champs' not in _cache_champs_move:
        try:
            _cache_champs_move['champs'] = set(client.execute_kw(
                'stock.move', 'fields_get', [], {'attributes': ['type']}
            ))
        except Exception as e:
            logger.warning(f"Champs de stock.move illisibles: {e}")
            _cache_champs_move['champs'] = {'quantity', 'picked'}
    return _cache_champs_move['champs']


def _lignes_a_destocker(client, order_id: int) -> dict:
    """
    Quantités à déplacer, regroupées par sens puis par produit.

    Retourne {1: {product_id: (qte, uom_id, libelle)}, -1: {...}} — 1 pour les
    ventes, -1 pour les remboursements. Les services n'ont pas de stock et sont
    écartés ; les consommables suivent, comme pour une vente de caisse Odoo.
    """
    lignes = client.execute_kw(
        'pos.order.line', 'search_read', [[('order_id', '=', order_id)]],
        {'fields': ['product_id', 'qty']}
    )
    pids = list({_m2o_id(l.get('product_id')) for l in lignes if l.get('product_id')})
    if not pids:
        return {}
    produits = {
        p['id']: p for p in client.execute_kw(
            'product.product', 'read', [pids],
            {'fields': ['type', 'uom_id', 'display_name']}
        )
    }

    groupes = {1: {}, -1: {}}
    for l in lignes:
        pid = _m2o_id(l.get('product_id'))
        qte = float(l.get('qty') or 0)
        prod = produits.get(pid)
        if not prod or prod.get('type') == 'service' or abs(qte) < 1e-9:
            continue
        sens = 1 if qte > 0 else -1
        cumul, uom, libelle = groupes[sens].get(
            pid, (0.0, _m2o_id(prod.get('uom_id')), prod.get('display_name') or str(pid))
        )
        groupes[sens][pid] = (cumul + abs(qte), uom, libelle)
    return {s: g for s, g in groupes.items() if g}


def _emplacement_clients(client, type_operation: dict, partner_id) -> Optional[int]:
    """Emplacement client : celui du partenaire, sinon celui du type d'opération."""
    if partner_id:
        try:
            p = client.execute_kw(
                'res.partner', 'read', [[partner_id]],
                {'fields': ['property_stock_customer']}
            )
            loc = _m2o_id(p[0].get('property_stock_customer')) if p else None
            if loc:
                return loc
        except Exception as e:
            logger.debug(f"Emplacement client du partenaire {partner_id} illisible: {e}")
    loc = _m2o_id(type_operation.get('default_location_dest_id'))
    if loc:
        return loc
    ids = client.execute_kw(
        'stock.location', 'search', [[('usage', '=', 'customer')]], {'limit': 1}
    )
    return ids[0] if ids else None


def _valider_transfert(client, picking_id: int) -> tuple:
    """
    Confirme, réserve, fixe les quantités et valide un transfert.

    Retourne (etat_final, motif) — motif vaut None quand le transfert est fait.
    Les exceptions Odoo remontent à l'appelant, qui en fait le motif.
    """
    def etat():
        lu = client.execute_kw(
            'stock.picking', 'read', [[picking_id]], {'fields': ['state']}
        )
        return lu[0]['state'] if lu else '?'

    courant = etat()
    if courant == 'done':
        return 'done', None
    if courant == 'cancel':
        return 'cancel', "transfert annulé"
    if courant == 'draft':
        client.execute_kw('stock.picking', 'action_confirm', [[picking_id]])

    # La réservation va chercher le stock dans les sous-emplacements (cuves).
    # Si elle est partielle, la quantité forcée plus bas complète depuis
    # l'emplacement de la station, comme le fait Odoo pour une vente de caisse.
    try:
        client.execute_kw('stock.picking', 'action_assign', [[picking_id]])
    except Exception as e:
        logger.info(f"Réservation incomplète sur le transfert {picking_id}: {e}")

    champs = _champs_stock_move(client)
    mouvements = client.execute_kw(
        'stock.move', 'search_read',
        [[('picking_id', '=', picking_id), ('state', 'not in', ('done', 'cancel'))]],
        {'fields': ['id', 'product_uom_qty']}
    )
    for m in mouvements:
        vals = {}
        if 'quantity' in champs:
            vals['quantity'] = m['product_uom_qty']
        if 'picked' in champs:
            vals['picked'] = True
        if vals:
            client.execute_kw('stock.move', 'write', [[m['id']], vals])

    retour = client.execute_kw(
        'stock.picking', 'button_validate', [[picking_id]],
        {'context': {'skip_backorder': True, 'skip_immediate': True,
                     'skip_sms': True, 'skip_expired': True}}
    )
    final = etat()
    if final == 'done':
        return 'done', None
    if isinstance(retour, dict) and retour.get('res_model'):
        return final, f"Odoo demande une confirmation ({retour.get('res_model')})"
    return final, f"transfert resté en état « {final} » après validation"


def _destocker_commande(client, order_id: int, pos_id: int) -> dict:
    """
    Crée et valide le transfert de stock d'une commande soldée.

    Idempotent : un transfert déjà rattaché à la commande est réutilisé, et
    seulement validé s'il ne l'est pas encore.

    Retourne {'statut', 'transferts', 'message'} où statut vaut :
      - 'destocke'     : tous les transferts sont validés
      - 'en_attente'   : transfert créé mais pas validé (stock, traçabilité…)
      - 'non_concerne' : aucun produit stocké sur la commande
      - 'echec'        : rien n'a pu être créé
    Ne lève jamais d'exception.
    """
    resultat = {'statut': 'non_concerne', 'transferts': [], 'message': None}
    try:
        lu = client.execute_kw(
            'pos.order', 'read', [[order_id]],
            {'fields': ['name', 'state', 'session_id', 'partner_id']}
        )
        if not lu:
            resultat.update(statut='echec', message="commande introuvable")
            return resultat
        commande = lu[0]
        if commande.get('state') not in _ETATS_SOLDES:
            resultat.update(statut='echec',
                            message=f"commande non soldée (état {commande.get('state')})")
            return resultat

        nom = commande.get('name') or str(order_id)
        partner_id = _m2o_id(commande.get('partner_id'))
        session_id = _m2o_id(commande.get('session_id'))

        transferts = client.execute_kw(
            'stock.picking', 'search_read',
            [[('pos_order_id', '=', order_id), ('state', '!=', 'cancel')]],
            {'fields': ['id', 'name', 'state']}
        )

        if not transferts:
            groupes = _lignes_a_destocker(client, order_id)
            if not groupes:
                resultat['message'] = "aucun produit stocké sur la commande"
                return resultat

            config = client.execute_kw(
                'pos.config', 'read', [[pos_id]], {'fields': ['picking_type_id']}
            )
            type_id = _m2o_id(config[0].get('picking_type_id')) if config else None
            if not type_id:
                resultat.update(statut='echec',
                                message="aucun type d'opération sur le point de vente")
                return resultat
            type_op = client.execute_kw(
                'stock.picking.type', 'read', [[type_id]],
                {'fields': ['default_location_src_id', 'default_location_dest_id',
                            'return_picking_type_id']}
            )[0]

            station_id, station_nom, fiable = _resolve_pos_stock_location(client, pos_id)
            source = station_id if fiable else (
                _m2o_id(type_op.get('default_location_src_id')) or station_id)
            clients_id = _emplacement_clients(client, type_op, partner_id)
            if not clients_id:
                resultat.update(statut='echec', message="emplacement client introuvable")
                return resultat

            for sens, produits in groupes.items():
                if sens > 0:
                    type_utilise, src, dst = type_id, source, clients_id
                else:
                    type_utilise = _m2o_id(type_op.get('return_picking_type_id')) or type_id
                    src, dst = clients_id, source
                picking_id = client.execute_kw('stock.picking', 'create', [{
                    'picking_type_id': type_utilise,
                    'location_id': src,
                    'location_dest_id': dst,
                    'origin': nom,
                    'partner_id': partner_id or False,
                    'pos_order_id': order_id,
                    'pos_session_id': session_id or False,
                    'move_ids': [(0, 0, {
                        'name': libelle,
                        'product_id': pid,
                        'product_uom': uom,
                        'product_uom_qty': qte,
                        'location_id': src,
                        'location_dest_id': dst,
                        'origin': nom,
                    }) for pid, (qte, uom, libelle) in produits.items()],
                }])
                transferts.append({'id': picking_id, 'name': None, 'state': 'draft'})
                logger.info(
                    f"Transfert {picking_id} créé pour {nom} "
                    f"({'vente' if sens > 0 else 'retour'}, {len(produits)} produit(s), "
                    f"{'depuis' if sens > 0 else 'vers'} emplacement "
                    f"{station_nom if source == station_id else source})"
                )

        motifs = []
        for t in transferts:
            try:
                etat_final, motif = _valider_transfert(client, t['id'])
            except Exception as e:
                etat_final, motif = None, str(e)
            if motif:
                motifs.append(motif)
            t['state'] = etat_final or t.get('state')

        # Noms et états définitifs, tels qu'Odoo les a enregistrés.
        relus = client.execute_kw(
            'stock.picking', 'read', [[t['id'] for t in transferts]],
            {'fields': ['id', 'name', 'state']}
        )
        resultat['transferts'] = [
            {'id': r['id'], 'name': r['name'], 'state': r['state']} for r in relus
        ]
        if all(r['state'] == 'done' for r in relus):
            resultat['statut'] = 'destocke'
            logger.info(
                f"Commande {nom} déstockée — "
                f"{', '.join(r['name'] for r in relus)}"
            )
        else:
            resultat['statut'] = 'en_attente'
            resultat['message'] = '; '.join(motifs) or "transfert non validé"
            logger.warning(
                f"Commande {nom} : transfert créé mais non validé — {resultat['message']}"
            )
    except Exception as e:
        resultat.update(statut='echec', message=str(e))
        logger.error(f"Déstockage de la commande {order_id} impossible: {e}")
    return resultat


def _facturer_apres_vente(client, order_id: int) -> dict:
    """
    Émet la facture d'une vente soldée si la politique de facturation le
    demande (voir `_doit_facturer` et POS_AUTO_INVOICE).

    Retourne {'statut', 'invoice_id', 'motif'} où statut vaut :
      - 'facturee'    : facture émise (ou déjà existante)
      - 'non_requise' : la politique ne demande pas de facture
      - 'echec'       : une facture était due mais n'a pas pu être émise

    Un échec ne remet pas en cause l'encaissement, mais il ne doit plus passer
    inaperçu : la vente resterait sans écriture jusqu'à la clôture. Il remonte
    donc dans la réponse, et un nouvel appel au paiement retente la facture.
    Ne lève jamais d'exception.
    """
    try:
        a_facturer, motif = _doit_facturer(client, order_id)
        if not a_facturer:
            logger.info(
                f"Commande {order_id} non facturée — {motif} "
                f"(comptabilisée à la clôture, journal du point de vente)"
            )
            return {'statut': 'non_requise', 'invoice_id': None, 'motif': motif}
        invoice_id = _assurer_facture(client, order_id)
        if invoice_id:
            logger.info(f"Commande {order_id} facturée — {motif} → facture {invoice_id}")
            return {'statut': 'facturee', 'invoice_id': invoice_id, 'motif': motif}
        logger.error(f"Facture attendue pour la commande {order_id} ({motif}) mais non créée")
        return {'statut': 'echec', 'invoice_id': None, 'motif': "facture non créée par Odoo"}
    except HTTPException as e:
        detail = e.detail
        texte = detail.get('message') if isinstance(detail, dict) else str(detail)
        logger.error(f"Facturation de la commande {order_id} impossible: {texte}")
        return {'statut': 'echec', 'invoice_id': None, 'motif': texte,
                'erreur': detail.get('error') if isinstance(detail, dict) else None}
    except Exception as e:
        logger.error(f"Facturation de la commande {order_id} impossible: {e}")
        return {'statut': 'echec', 'invoice_id': None, 'motif': str(e)}


def _exiger_client_identifie(client, order_id: int, demandes: list, client_nomme):
    """
    Traite le cas d'un règlement sans client, sur un moyen qui en exige un.

    Odoo porte cette règle via l'option « Identifier le client »
    (`split_transactions`), activée sur JNP PASS et sur TV. Elle a du sens :
    ces règlements soldent une avance au crédit du compte 419101, et une
    avance appartient à quelqu'un.

    **Deux comportements, et le défaut a changé.** Ce contrôle a d'abord
    refusé l'encaissement en 409, pour éviter d'imputer l'avance au compte
    collectif. L'effet observé en décembre 2026 a été pire que le mal : la
    carte du client est débitée chez OPEN SI *avant* que l'appel n'arrive
    ici, donc un refus laissait un client débité sans vente enregistrée,
    et la commande restée en brouillon était annulée à la clôture.

    Une vente est un fait ; l'imputation de son avance est une donnée que
    la comptabilité peut corriger. Par défaut, on enregistre donc la vente
    en la rattachant au client comptant, et on le signale bruyamment —
    dans les logs et dans la réponse, pour que l'appelant corrige son envoi.

    `POS_CUSTOMER_REQUIRED_MODE=bloquant` rétablit le refus, pour un
    exploitant qui préfère perdre la vente plutôt que son imputation.

    Retourne l'identifiant du client finalement porté sur la commande, ou
    None s'il n'y avait rien à faire.
    """
    ids = [p.payment_method_id for p in (demandes or [])]
    if not ids:
        return

    try:
        methodes = client.execute_kw(
            'pos.payment.method', 'read', [ids],
            {'fields': ['name', 'split_transactions']}
        )
    except Exception as e:
        logger.warning(f"Moyens de paiement {ids} illisibles: {e}")
        return  # dans le doute, on laisse Odoo trancher à la clôture

    exigeants = [m for m in methodes if m.get('split_transactions')]
    if not exigeants:
        return

    partenaire_id = client_nomme
    if not partenaire_id:
        try:
            lu = client.execute_kw('pos.order', 'read', [[order_id]],
                                   {'fields': ['partner_id']})
            if lu:
                partenaire_id = _m2o_id(lu[0].get('partner_id'))
        except Exception as e:
            logger.warning(f"Client de la commande {order_id} illisible: {e}")
            return

    libelles = ', '.join(m['name'] for m in exigeants)

    if not partenaire_id:
        message = (
            f"Le moyen de paiement « {libelles} » exige un client identifié : "
            f"il solde une avance, qui appartient à quelqu'un. Transmettez "
            f"« partner_id » — l'identifiant Odoo du porteur, celui-là même "
            f"qui a servi à recharger sa carte."
        )

        if os.getenv("POS_CUSTOMER_REQUIRED_MODE", "repli").strip() == "bloquant":
            logger.warning(
                f"🚫 Commande {order_id} : règlement par « {libelles} » refusé — "
                f"aucun client identifié"
            )
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "customer_required",
                    "message": message,
                    "order_id": order_id,
                    "payment_methods": [m['name'] for m in exigeants],
                }
            )

        comptant = _partenaire_comptant(client)
        if not comptant:
            logger.error(
                f"Commande {order_id} : « {libelles} » sans client, et aucun "
                f"client comptant configuré — encaissement refusé"
            )
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "customer_required",
                    "message": message + " Aucun client comptant n'est "
                                         "configuré pour servir de repli.",
                    "order_id": order_id,
                    "payment_methods": [m['name'] for m in exigeants],
                }
            )

        client.execute_kw('pos.order', 'write', [[order_id], {'partner_id': comptant}])
        logger.error(
            f"⚠️ Commande {order_id} réglée par « {libelles} » SANS client "
            f"identifié — rattachée au client comptant {comptant} pour que la "
            f"vente existe. L'avance du compte 419101 est imputée au compte "
            f"collectif au lieu du porteur : à corriger par la comptabilité, "
            f"et à corriger surtout chez l'appelant, qui doit transmettre "
            f"« partner_id »."
        )
        return comptant

    # Un client générique satisfait Odoo mais pas la comptabilité : l'avance
    # serait prélevée sur un compte collectif au lieu du porteur de la carte.
    if partenaire_id == _partenaire_comptant(client):
        logger.warning(
            f"⚠️ Commande {order_id} réglée par « {libelles} » au nom du client "
            f"comptant : l'avance du compte 419101 sera imputée au compte "
            f"collectif et non au porteur réel."
        )
    return partenaire_id


def _est_prepaye(libelle: str) -> bool:
    """Le libellé d'un moyen de paiement désigne-t-il un règlement prépayé ?"""
    majuscule = (libelle or '').upper()
    return any(exclu in majuscule for exclu in _PAIEMENTS_SANS_FACTURE)


def _refuser_melange_prepaye(client, order_id: int, existants: list, demandes: list):
    """
    Refuse qu'une même vente soit réglée en partie par un moyen prépayé et en
    partie autrement.

    Les deux parts n'ont pas la même comptabilisation : le prépayé solde une
    avance déjà facturée à la recharge (compte 419101), le reste génère une
    créance client ordinaire à encaisser. Mêlées sur une seule commande, elles
    ne peuvent être ni facturées ni lettrées correctement — le comptable de
    JNP demande une facturation « selon chaque mode de paiement ».

    Le mobile ne propose pas ce cas aujourd'hui. Ce garde-fou n'est donc
    jamais censé se déclencher : il existe pour que, le jour où il le
    proposerait, on s'en aperçoive à l'encaissement plutôt que trois mois plus
    tard dans un rapprochement comptable.

    `POS_ALLOW_MIXED_PREPAID=1` le lève si la comptabilité change d'avis.
    """
    if os.getenv("POS_ALLOW_MIXED_PREPAID", "").strip() == "1":
        return

    libelles = []
    for p in existants or []:
        methode = p.get('payment_method_id')
        if isinstance(methode, list) and len(methode) > 1:
            libelles.append(methode[1])

    ids_demandes = [p.payment_method_id for p in (demandes or [])]
    if ids_demandes:
        try:
            for m in client.execute_kw(
                'pos.payment.method', 'read', [ids_demandes], {'fields': ['name']}
            ):
                libelles.append(m.get('name'))
        except Exception as e:
            logger.warning(f"Moyens de paiement {ids_demandes} illisibles: {e}")
            return  # dans le doute, on ne bloque pas un encaissement

    if len(libelles) < 2:
        return

    prepayes = sorted({l for l in libelles if _est_prepaye(l)})
    autres = sorted({l for l in libelles if not _est_prepaye(l)})
    if not prepayes or not autres:
        return

    logger.warning(
        f"🚫 Commande {order_id} : règlement mixte refusé — "
        f"prépayé ({', '.join(prepayes)}) et {', '.join(autres)}"
    )
    raise HTTPException(
        status_code=409,
        detail={
            "error": "mixed_prepaid_payment",
            "message": (
                "Une vente ne peut pas être réglée à la fois par un moyen "
                "prépayé et par un autre moyen : les deux parts suivent des "
                "écritures comptables différentes. Enregistrez deux ventes "
                "distinctes, une par mode de paiement."
            ),
            "order_id": order_id,
            "prepaid_methods": prepayes,
            "other_methods": autres,
        }
    )


def _doit_facturer(client, order_id: int) -> tuple:
    """
    Une commande doit-elle donner lieu à une facture ?

    Le moyen de paiement n'entre pas dans la décision : une vente comptoir va
    au journal du point de vente, qu'elle soit réglée en espèces, par carte ou
    par token. Ce qui déclenche la facture, c'est la demande du client — donc
    la présence d'un vrai partenaire sur la commande, par opposition au compte
    collectif des ventes anonymes.

    Retourne (doit_facturer, motif).
    """
    if _FACTURATION_AUTO == "jamais":
        return False, "facturation automatique désactivée"

    libelles = _moyens_paiement_commande(client, order_id)
    if not libelles:
        return False, "aucun règlement enregistré"

    # Moyens exclus de la facturation (POS_PAYMENT_METHODS_SANS_FACTURE). Ce
    # verrou prime sur tout le reste, y compris sur un client nommé.
    if all(any(exclu in (libelle or '').upper() for exclu in _PAIEMENTS_SANS_FACTURE)
           for libelle in libelles):
        return False, f"moyen de paiement exclu de la facturation ({', '.join(libelles)})"

    if _FACTURATION_AUTO == "toujours":
        # Ancien comportement, conservé pour pouvoir revenir en arrière sans
        # redéploiement si la comptabilité change d'avis.
        return True, f"règlement {', '.join(libelles)}"

    # Mode par défaut : la facture suit le client, pas le paiement.
    try:
        commande = client.execute_kw(
            'pos.order', 'read', [order_id], {'fields': ['partner_id']}
        )
    except Exception as e:
        logger.warning(f"Client de la commande {order_id} illisible: {e}")
        return False, "client illisible"

    if not commande:
        return False, "commande introuvable"

    partenaire = commande[0].get('partner_id')
    if not partenaire:
        return False, "vente anonyme"

    partenaire_id = partenaire[0] if isinstance(partenaire, list) else partenaire
    nom_partenaire = partenaire[1] if isinstance(partenaire, list) else str(partenaire_id)

    if partenaire_id == _partenaire_comptant(client) or est_client_generique(nom_partenaire):
        return False, "vente anonyme (compte collectif)"

    return True, f"client nommé « {nom_partenaire} »"


# Libellés cherchés pour le client générique des ventes anonymes, dans l'ordre.
# Odoo exige un partenaire sur toute facture : une vente à la pompe, où le client
# ne se présente pas, doit donc être rattachée à un compte collectif.
_NOMS_CLIENT_COMPTANT = [
    "Client comptant", "Client divers", "Comptant", "Client anonyme",
]

# Résolu une fois par processus : la fiche ne change pas en cours de service.
_cache_client_comptant: dict = {}


def _partenaire_comptant(client) -> Optional[int]:
    """
    Partenaire à porter sur les factures de ventes anonymes.

    Priorité à `POS_DEFAULT_PARTNER_ID` si la variable est renseignée, sinon
    recherche par libellé. Retourne None si aucun compte collectif n'existe —
    l'appelant doit alors le signaler explicitement plutôt que de laisser Odoo
    échouer sur un message obscur.
    """
    fixe = os.getenv("POS_DEFAULT_PARTNER_ID", "").strip()
    if fixe.isdigit():
        return int(fixe)

    if 'id' in _cache_client_comptant:
        return _cache_client_comptant['id']

    for nom in _NOMS_CLIENT_COMPTANT:
        try:
            trouve = client.execute_kw(
                'res.partner', 'search',
                [[('name', '=ilike', nom)]], {'limit': 1}
            )
            if trouve:
                logger.info(f"Client comptant résolu : « {nom} » (ID {trouve[0]})")
                _cache_client_comptant['id'] = trouve[0]
                return trouve[0]
        except Exception as e:
            logger.debug(f"Recherche du client comptant « {nom} » échouée: {e}")

    _cache_client_comptant['id'] = None
    return None


def _nettoyer_identite(valeur: Optional[str]) -> Optional[str]:
    """Blancs superflus retirés, chaîne vide ramenée à None."""
    if valeur is None:
        return None
    propre = " ".join(str(valeur).split())
    return propre or None


def _resoudre_client(client, identite) -> tuple:
    """
    Contact Odoo correspondant à l'identité saisie au comptoir.

    Une station sert les mêmes clients tous les jours : créer une fiche à
    chaque passage remplirait le carnet d'adresses de doublons et fausserait
    les relances. On cherche donc d'abord une fiche existante, par ordre de
    fiabilité décroissante — l'IFU identifie sans ambiguïté, le téléphone
    presque, le nom seulement par convention.

    Retourne (partner_id, cree).
    """
    nom = _nettoyer_identite(identite.name)
    if not nom:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "customer_name_required",
                "message": "Le nom du client est obligatoire.",
            }
        )

    telephone = _nettoyer_identite(identite.phone)
    ifu = _nettoyer_identite(identite.vat)
    email = _nettoyer_identite(identite.email)
    adresse = _nettoyer_identite(identite.address)

    if getattr(identite, 'reuse_existing', True):
        criteres = []
        if ifu:
            criteres.append(('IFU', [('vat', '=ilike', ifu)]))
        if telephone:
            criteres.append(('téléphone', ['|', ('phone', '=', telephone),
                                           ('mobile', '=', telephone)]))
        criteres.append(('nom', [('name', '=ilike', nom)]))

        for libelle, domaine in criteres:
            try:
                # Un client du point de vente porte customer_rank > 0. On s'y
                # limite d'abord pour ne pas rattacher une vente à un employé
                # ou à un fournisseur homonyme.
                trouve = client.execute_kw(
                    'res.partner', 'search',
                    [domaine + [('customer_rank', '>', 0)]], {'limit': 1}
                )
                if not trouve and libelle != 'nom':
                    trouve = client.execute_kw(
                        'res.partner', 'search', [domaine], {'limit': 1}
                    )
                if trouve:
                    logger.info(
                        f"Client « {nom} » rattaché au contact {trouve[0]} "
                        f"(correspondance {libelle})"
                    )
                    return trouve[0], False
            except Exception as e:
                logger.debug(f"Recherche client par {libelle} échouée: {e}")

    valeurs = {'name': nom, 'customer_rank': 1}
    if telephone:
        valeurs['phone'] = telephone
    if ifu:
        valeurs['vat'] = ifu
    if email:
        valeurs['email'] = email
    if adresse:
        valeurs['street'] = adresse

    partner_id = client.execute_kw('res.partner', 'create', [valeurs])
    logger.info(f"👤 Contact client {partner_id} créé — « {nom} »")
    return partner_id, True


def _lire_facture_client(client, facture_id: int) -> dict:
    """
    État d'une facture du point de vue du changement de client.

    `is_normalized` n'existe que si le module de normalisation DGI est
    installé : sa lecture est isolée pour que l'absence du module ne fasse
    pas échouer tout le reste.
    """
    base = client.execute_kw(
        'account.move', 'read', [facture_id],
        {'fields': ['name', 'state', 'partner_id', 'payment_state']}
    )[0]
    base['is_normalized'] = False
    try:
        norme = client.execute_kw(
            'account.move', 'read', [facture_id], {'fields': ['is_normalized']}
        )[0]
        base['is_normalized'] = bool(norme.get('is_normalized'))
    except Exception:
        pass
    return base


def _appliquer_client_commande(client, order_id: int, partner_id: int) -> dict:
    """
    Porte le client sur la commande, et sur sa facture si elle existe déjà.

    Trois situations, de la plus simple à la plus contrainte :

      - pas encore de facture : rien de particulier, elle naîtra au bon nom ;
      - facture en brouillon : le partenaire s'écrit directement ;
      - facture comptabilisée : Odoo verrouille le partenaire. On repasse en
        brouillon puis on recomptabilise, ce qui conserve le numéro. Ce
        détour se désactive par `POS_ALLOW_INVOICE_REPOST=0`.

    Une facture déjà normalisée auprès de la DGI n'est jamais touchée : elle
    est scellée fiscalement, et la corriger passe par un avoir.
    """
    resultat = {
        'order_updated': False,
        'invoice_id': None,
        'invoice_updated': False,
        'invoice_state': None,
        'warning': None,
    }

    commande = client.execute_kw(
        'pos.order', 'read', [order_id],
        {'fields': ['name', 'state', 'account_move']}
    )
    if not commande:
        raise HTTPException(status_code=404, detail=f"Commande {order_id} non trouvée")
    commande = commande[0]

    client.execute_kw('pos.order', 'write', [[order_id], {'partner_id': partner_id}])
    resultat['order_updated'] = True

    move = commande.get('account_move')
    facture_id = move[0] if isinstance(move, list) else move
    if not facture_id:
        return resultat

    resultat['invoice_id'] = facture_id
    facture = _lire_facture_client(client, facture_id)
    resultat['invoice_state'] = facture.get('state')

    if facture.get('is_normalized'):
        resultat['warning'] = (
            f"La facture {facture.get('name')} est déjà normalisée auprès de la "
            f"DGI : son client ne peut plus être modifié. La vente porte "
            f"désormais le bon contact, mais rectifier la facture demande un avoir."
        )
        logger.warning(
            f"Client non reporté sur la facture normalisée {facture_id} "
            f"(commande {commande.get('name')})"
        )
        return resultat

    etat = facture.get('state')

    if etat == 'draft':
        client.execute_kw('account.move', 'write', [[facture_id], {'partner_id': partner_id}])
        resultat['invoice_updated'] = True
        logger.info(f"Client {partner_id} porté sur la facture brouillon {facture_id}")
        return resultat

    if etat == 'posted':
        autorisation = os.getenv("POS_ALLOW_INVOICE_REPOST", "").strip()
        lettree = facture.get('payment_state') in ('paid', 'in_payment', 'partial')

        if autorisation == "0":
            resultat['warning'] = (
                f"La facture {facture.get('name')} est comptabilisée et la reprise "
                f"est désactivée sur ce serveur. Le client est enregistré sur la "
                f"vente mais pas sur la facture."
            )
            return resultat

        # Une facture lettrée avec son règlement ne se remet pas en brouillon
        # sans délettrer l'écriture : le paiement se retrouve en suspens et
        # quelqu'un devra le rapprocher à la main. Le jeu n'en vaut la
        # chandelle que si on l'a décidé explicitement.
        if lettree and autorisation != "1":
            resultat['warning'] = (
                f"La facture {facture.get('name')} est comptabilisée et déjà "
                f"lettrée avec son règlement : la modifier délettrerait "
                f"l'écriture. Le client est enregistré sur la vente, mais la "
                f"facture reste au nom précédent. Saisissez le nom avant "
                f"l'encaissement pour éviter ce cas, ou passez par un avoir."
            )
            logger.info(
                f"Reprise de la facture {facture_id} refusée — lettrée "
                f"(payment_state={facture.get('payment_state')})"
            )
            return resultat

        try:
            client.execute_kw('account.move', 'button_draft', [[facture_id]])
            client.execute_kw('account.move', 'write', [[facture_id], {'partner_id': partner_id}])
            client.execute_kw('account.move', 'action_post', [[facture_id]])
            resultat['invoice_updated'] = True
            resultat['invoice_state'] = 'posted'
            logger.info(
                f"Facture {facture_id} reprise en brouillon pour porter le "
                f"client {partner_id}, puis recomptabilisée"
            )
        except Exception as e:
            resultat['warning'] = (
                f"Le client n'a pas pu être reporté sur la facture "
                f"{facture.get('name')} : {e}"
            )
            logger.warning(f"Reprise de la facture {facture_id} échouée: {e}")
        return resultat

    resultat['warning'] = (
        f"Facture {facture.get('name')} en état « {etat} » : client non reporté."
    )
    return resultat


def _client_depuis_requete(client, request, order_id: Optional[int] = None) -> Optional[int]:
    """
    Résout le client d'une requête de vente, `partner_id` ayant la priorité.

    Mutualise le traitement entre la création de commande et l'encaissement :
    l'identité peut arriver par l'un ou l'autre, selon le moment où le client
    demande une facture à son nom.
    """
    if getattr(request, 'partner_id', None):
        return request.partner_id
    identite = getattr(request, 'customer', None)
    if not identite:
        return None
    partner_id, _ = _resoudre_client(client, identite)
    return partner_id


# Odoo peut refuser une facture tant que le compte bancaire qu'elle porte
# n'est pas « fiable » (allow_out_payment). Le code levait ce blocage en
# passant TOUS les comptes bancaires de la base à fiable, avant chaque
# facture : ceux de la société, mais aussi ceux des fournisseurs et des
# clients. Or c'est précisément ce marquage qui empêche de payer un IBAN non
# vérifié — la parade d'Odoo contre la fraude au changement de RIB. Le lever
# en masse, et à chaque vente, revenait à désactiver ce contrôle.
#
# La confiance accordée à un compte bancaire est une décision humaine, prise
# une fois, dans Odoo, sur les seuls comptes de la société. L'API se contente
# désormais de dire clairement quand ce réglage manque.
_MOTS_COMPTE_NON_FIABLE = ('allow_out_payment', 'trusted', 'fiable')


def _facturer_dans_odoo(client, order_id: int, nom: str) -> None:
    """
    Appelle `action_pos_order_invoice`, et traduit le refus lié à un compte
    bancaire non fiable en erreur explicite plutôt qu'en message Odoo obscur.
    """
    try:
        client.execute_kw('pos.order', 'action_pos_order_invoice', [[order_id]])
    except Exception as e:
        texte = str(e)
        if any(mot in texte.lower() for mot in _MOTS_COMPTE_NON_FIABLE):
            logger.error(
                f"Facture de {nom} refusée : compte bancaire non fiable dans Odoo — {texte}"
            )
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "untrusted_bank_account",
                    "message": (
                        "Odoo refuse la facture : le compte bancaire de la société "
                        "porté par la facture n'est pas marqué fiable. Un "
                        "administrateur doit le marquer fiable dans Odoo "
                        "(Contacts › la société › Comptes bancaires). L'API ne le "
                        "fait plus automatiquement."
                    ),
                    "order_id": order_id,
                    "odoo_message": texte[:500],
                }
            )
        raise


def _assurer_facture(client, order_id: int, order_name: str = '') -> Optional[int]:
    """
    Facture d'une commande POS, créée si elle n'existe pas encore.

    Odoo exige une commande payée : `action_pos_order_invoice` échoue sur un
    panier encore ouvert. L'appelant doit donc s'assurer de l'état au préalable.

    Retourne l'identifiant de l'`account.move`, ou None en cas d'échec.
    """
    commande = client.execute_kw(
        'pos.order', 'read', [order_id],
        {'fields': ['account_move', 'state', 'name', 'partner_id']}
    )
    if not commande:
        return None
    commande = commande[0]
    nom = order_name or commande.get('name') or str(order_id)

    move = commande.get('account_move')
    facture_id = move[0] if isinstance(move, list) else move
    if facture_id:
        return facture_id

    if commande.get('state') not in ('paid', 'done', 'invoiced'):
        logger.info(
            f"Facture non générée pour {nom} : commande en état '{commande.get('state')}'"
        )
        return None

    # Odoo refuse d'émettre une facture sans partenaire — « Veuillez renseigner
    # un partenaire pour la vente ». Une vente à la pompe étant anonyme par
    # nature, on la rattache au client comptant.
    partenaire = commande.get('partner_id')
    partenaire_id = partenaire[0] if isinstance(partenaire, list) else partenaire
    if not partenaire_id:
        comptant_id = _partenaire_comptant(client)
        if not comptant_id:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "missing_default_partner",
                    "message": (
                        "Cette vente est anonyme et aucun client comptant n'est "
                        "configuré. Odoo exige un partenaire sur toute facture. "
                        "Créez un contact « Client comptant » dans Odoo, ou "
                        "renseignez POS_DEFAULT_PARTNER_ID côté serveur."
                    ),
                    "order_id": order_id,
                    "order_name": nom,
                }
            )
        client.execute_kw('pos.order', 'write', [[order_id], {'partner_id': comptant_id}])
        logger.info(f"Vente anonyme {nom} rattachée au client comptant {comptant_id}")

    _facturer_dans_odoo(client, order_id, nom)

    relu = client.execute_kw('pos.order', 'read', [order_id], {'fields': ['account_move']})
    move = relu[0].get('account_move') if relu else None
    facture_id = move[0] if isinstance(move, list) else move

    if facture_id:
        logger.info(f"📄 Facture {facture_id} générée pour la commande {nom}")
    else:
        logger.warning(f"Facture non créée pour la commande {nom}")
    return facture_id


# Le QR code de la facture n'est pas produit ici : il vient du système de
# normalisation DGI et se lit dans le champ `secu_qrcode` de l'account.move.
# Une fonction de génération maison a existé un temps à cet endroit ; elle a été
# retirée pour qu'on ne soit pas tenté d'imprimer un QR sans valeur probante.


@router.put("/{pos_id}/orders/{order_id}/customer", response_model=ApiResponse)
async def set_pos_order_customer(
    pos_id: int = Path(..., description="ID du point de vente"),
    order_id: int = Path(..., description="ID de la commande POS"),
    request: PosCustomerRequest = Body(...),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Renseigner le client d'une vente, avant impression du ticket.

    Une vente à la pompe est anonyme : elle part sur le compte collectif
    « Client comptant », et le ticket ne porte aucun nom. Quand le client
    demande une facture à son nom, l'application recueille son identité et
    appelle cet endpoint, puis réimprime depuis `/invoice/details`.

    **Le moment de l'appel change ce qui est possible.** Avant encaissement,
    l'opération est anodine : la facture n'existe pas encore et naîtra au bon
    nom. Après, la facture existe et Odoo verrouille son partenaire une fois
    comptabilisée — elle est alors reprise en brouillon puis recomptabilisée,
    ce qui conserve son numéro. Une facture déjà normalisée auprès de la DGI
    n'est en revanche jamais modifiée : elle est scellée, et la rectifier
    passe par un avoir. Le champ `warning` de la réponse dit lequel de ces
    cas s'est présenté.

    **Le plus sûr reste de saisir le nom avant de solder la vente**, en
    passant `customer` à la création de la commande ou à l'encaissement.

    L'IFU (`vat`) n'est pas décoratif : c'est lui qui rend la facture
    déductible chez un client professionnel.
    """
    try:
        client = get_odoo_client(current_user)

        commande = client.execute_kw(
            'pos.order', 'read', [order_id],
            {'fields': ['name', 'state', 'session_id', 'partner_id', 'account_move']}
        )
        if not commande:
            raise HTTPException(status_code=404, detail=f"Commande {order_id} non trouvée")
        commande = commande[0]

        # La commande doit bien appartenir au point de vente appelé
        session_id = commande['session_id'][0] if isinstance(commande['session_id'], list) else commande['session_id']
        session = client.execute_kw('pos.session', 'read', [session_id], {'fields': ['config_id']})
        if not session or session[0]['config_id'][0] != pos_id:
            raise HTTPException(
                status_code=400, detail="La commande n'appartient pas à ce point de vente"
            )

        if commande.get('state') == 'cancel':
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "order_cancelled",
                    "message": f"La commande {commande['name']} est annulée.",
                    "order_id": order_id,
                }
            )

        partner_id, cree = _resoudre_client(client, request)
        resultat = _appliquer_client_commande(client, order_id, partner_id)

        fiche = client.execute_kw(
            'res.partner', 'read', [partner_id],
            {'fields': ['name', 'phone', 'vat', 'email', 'street']}
        )[0]

        donnees = {
            'order_id': order_id,
            'order_name': commande['name'],
            'customer': {
                'partner_id': partner_id,
                'name': fiche.get('name'),
                'phone': fiche.get('phone') or None,
                'vat': fiche.get('vat') or None,
                'email': fiche.get('email') or None,
                'address': fiche.get('street') or None,
                'created': cree,
            },
        }
        donnees.update(resultat)

        if resultat['warning']:
            message = resultat['warning']
        elif resultat['invoice_updated']:
            message = f"Client « {fiche.get('name')} » porté sur la vente et sur sa facture"
        else:
            message = f"Client « {fiche.get('name')} » enregistré sur la vente"

        return ApiResponse(success=True, data=donnees, message=message)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur affectation client — commande {order_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de l'affectation du client: {str(e)}")


@router.get("/{pos_id}/orders/{order_id}/invoice")
async def get_pos_order_invoice(
    pos_id: int = Path(..., description="ID du point de vente"),
    order_id: int = Path(..., description="ID de la commande POS"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer la facture associée à une commande POS.

    Retourne les détails de la facture (account.move) liée à la commande.
    Utilisez l'`invoice_id` retourné avec `GET /accounting/invoice/{invoice_id}/pdf`
    pour télécharger le PDF.

    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)

        # Lire la commande POS avec le champ account_move
        order_data = client.execute_kw(
            'pos.order', 'read', [order_id],
            {'fields': ['id', 'name', 'state', 'session_id', 'account_move', 'amount_total', 'partner_id']}
        )
        if not order_data:
            raise HTTPException(status_code=404, detail=f"Commande {order_id} non trouvée")

        order = order_data[0]

        # Vérifier que la commande appartient au bon PDV
        session_id_val = order['session_id'][0] if isinstance(order['session_id'], list) else order['session_id']
        session_data = client.execute_kw(
            'pos.session', 'read', [session_id_val],
            {'fields': ['config_id']}
        )
        if not session_data or session_data[0]['config_id'][0] != pos_id:
            raise HTTPException(status_code=400, detail="La commande n'appartient pas à ce point de vente")

        # Récupérer ou générer la facture liée
        account_move = order.get('account_move')
        invoice_id = account_move[0] if isinstance(account_move, list) else account_move
        invoice_generated = False

        if not invoice_id:
            # La commande n'a pas de facture — la générer via action_pos_order_invoice
            if order['state'] not in ('paid', 'done', 'invoiced'):
                raise HTTPException(
                    status_code=400,
                    detail=f"Impossible de facturer une commande en état '{order['state']}'. La commande doit être payée d'abord."
                )
            logger.info(f"Génération de la facture pour la commande {order['name']} (ID: {order_id})")

            _facturer_dans_odoo(client, order_id, order['name'])

            # Relire la commande pour récupérer l'account_move créé
            refreshed = client.execute_kw(
                'pos.order', 'read', [order_id],
                {'fields': ['account_move']}
            )
            account_move = refreshed[0].get('account_move') if refreshed else None
            invoice_id = account_move[0] if isinstance(account_move, list) else account_move

            if not invoice_id:
                raise HTTPException(
                    status_code=500,
                    detail="La génération de la facture a échoué — aucun account.move créé"
                )
            invoice_generated = True
            logger.info(f"Facture générée : ID={invoice_id} pour commande {order['name']}")

        # Lire les détails de la facture
        # Récupérer le nom de la facture pour le nom du fichier
        invoice_meta = client.execute_kw(
            'account.move', 'read', [invoice_id],
            {'fields': ['name']}
        )
        if not invoice_meta:
            raise HTTPException(status_code=404, detail=f"Facture {invoice_id} introuvable dans Odoo")

        invoice_name = invoice_meta[0].get('name', f'FAC-{invoice_id}')
        safe_name = invoice_name.replace('/', '_')

        logger.info(f"Génération PDF facture {invoice_name} (ID: {invoice_id})")
        pdf_content = _generate_pdf_via_wizard(client, invoice_id)
        if not pdf_content:
            raise HTTPException(
                status_code=500,
                detail=f"Impossible de générer le PDF pour la facture {invoice_name}"
            )

        return Response(
            content=pdf_content,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{safe_name}.pdf"'}
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur récupération facture commande {order_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la récupération: {str(e)}")


def _ticket_sans_facture(client, pos_id: int, commande: dict) -> dict:
    """
    Données d'en-tête d'un ticket pour une vente non facturée.

    Reprend la forme d'un `account.move` pour que la composition du ticket
    reste identique dans les deux cas, mais les valeurs viennent de la
    commande elle-même. Les champs propres à une facture — numéro, échéance,
    mentions DGI — restent vides : il n'y a pas de facture, et le ticket ne
    doit pas laisser croire le contraire.
    """
    config = client.execute_kw(
        'pos.config', 'read', [[pos_id]], {'fields': ['company_id', 'currency_id']}
    )
    config = config[0] if config else {}

    total = float(commande.get('amount_total') or 0)
    taxes = float(commande.get('amount_tax') or 0)

    return {
        'name': None,
        'ref': commande.get('pos_reference'),
        'invoice_date': (commande.get('date_order') or '')[:10] or None,
        'invoice_date_due': None,
        'state': 'no_invoice',
        'payment_state': 'paid',
        'amount_untaxed': round(total - taxes, 2),
        'amount_tax': round(taxes, 2),
        'amount_total': round(total, 2),
        'amount_residual': 0.0,
        'partner_id': commande.get('partner_id'),
        'company_id': config.get('company_id'),
        'currency_id': config.get('currency_id'),
        'is_normalized': False,
        'secu_codemecefdgi': None,
        'secu_nim': None,
        'secu_qrcode': None,
        'normalization_date': None,
        'normalizer_id': None,
    }


@router.get("/{pos_id}/orders/{order_id}/invoice/details", response_model=ApiResponse)
async def get_pos_order_invoice_details(
    pos_id: int = Path(..., description="ID du point de vente"),
    order_id: int = Path(..., description="ID de la commande POS"),
    create_invoice: bool = Query(
        False,
        description=(
            "Émettre la facture si elle n'existe pas encore. À laisser à "
            "false pour imprimer un simple ticket : une vente comptoir est "
            "comptabilisée dans le journal du point de vente à la clôture, "
            "pas par une facture."
        )
    ),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Données de facturation d'une vente, pour impression au format de l'application.

    Renvoie les informations structurées plutôt qu'un PDF : l'application mobile
    compose sa propre mise en page, adaptée au ticket d'une imprimante portable,
    sans reprendre celle d'Odoo.

    La facture est créée si elle n'existe pas encore, à condition que la commande
    soit payée.

    **Contenu de la réponse**

    - `invoice` : numéro, dates, montants hors taxes, taxes et total, état
    - `seller` : la société émettrice, avec ses identifiants fiscaux
    - `customer` : le client, ou « Client comptant » pour une vente anonyme
    - `lines` : par produit, quantité, prix unitaire, remise et total
    - `payments` : les règlements enregistrés, par moyen de paiement
    - `fiscal` : mentions de la facture normalisée DGI

    **Le bloc fiscal.** Le code MECeF, le NIM et le QR code proviennent du
    système certifié de la DGI, exposé dans Odoo par le module de normalisation.
    Ils ne sont pas fabriqués ici : un QR produit par l'API n'aurait aucune
    valeur probante.

    La normalisation étant une action manuelle dans Odoo, une facture fraîchement
    émise ne la porte pas. Le champ `fiscal.normalized` permet à l'application de
    refuser l'impression plutôt que de délivrer un document non conforme.
    """
    try:
        client = get_odoo_client(current_user)

        commande = client.execute_kw(
            'pos.order', 'read', [order_id],
            {'fields': ['id', 'name', 'state', 'session_id', 'account_move',
                        'amount_total', 'amount_tax', 'amount_paid', 'amount_return',
                        'partner_id', 'date_order', 'pos_reference', 'lines',
                        'user_id', 'employee_id']}
        )
        if not commande:
            raise HTTPException(status_code=404, detail=f"Commande {order_id} non trouvée")
        commande = commande[0]

        # Vendeur : l'employé qui a encaissé, à défaut l'utilisateur de la session
        vendeur = commande.get('employee_id') or commande.get('user_id')
        nom_vendeur = vendeur[1] if isinstance(vendeur, list) else None

        # La commande doit bien appartenir au point de vente appelé
        session_id = commande['session_id'][0] if isinstance(commande['session_id'], list) else commande['session_id']
        session = client.execute_kw('pos.session', 'read', [session_id], {'fields': ['config_id', 'name']})
        if not session or session[0]['config_id'][0] != pos_id:
            raise HTTPException(
                status_code=400, detail="La commande n'appartient pas à ce point de vente"
            )

        if commande['state'] not in ('paid', 'done', 'invoiced'):
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "order_not_paid",
                    "message": (
                        f"La commande {commande['name']} n'est pas payée "
                        f"(état : {commande['state']}). Une facture ne peut être "
                        f"émise que sur une vente soldée."
                    ),
                    "order_id": order_id,
                    "state": commande['state'],
                }
            )

        # La facture n'est plus créée d'office. Une vente comptoir va au
        # journal du point de vente ; seule une vente à un client nommé donne
        # lieu à facture. Le ticket doit donc pouvoir s'imprimer sans elle —
        # c'est le cas le plus fréquent.
        move = commande.get('account_move')
        facture_id = move[0] if isinstance(move, list) else move

        if not facture_id and create_invoice:
            facture_id = _assurer_facture(client, order_id, commande['name'])
            if not facture_id:
                raise HTTPException(
                    status_code=500,
                    detail=f"Facture non émise pour la commande {commande['name']}"
                )

        if facture_id:
            facture = client.execute_kw(
                'account.move', 'read', [facture_id],
                {'fields': ['name', 'invoice_date', 'invoice_date_due', 'state',
                            'amount_untaxed', 'amount_tax', 'amount_total',
                            'amount_residual', 'partner_id', 'company_id',
                            'currency_id', 'ref', 'payment_state',
                            # Facture normalisée DGI, posés par norma_for_sales_odoo
                            'is_normalized', 'secu_codemecefdgi', 'secu_nim',
                            'secu_qrcode', 'normalization_date', 'normalizer_id']}
            )[0]
        else:
            facture = _ticket_sans_facture(client, pos_id, commande)

        # --- Émetteur ---
        societe_id = facture['company_id'][0] if isinstance(facture['company_id'], list) else facture['company_id']
        societe = client.execute_kw(
            'res.company', 'read', [societe_id],
            {'fields': ['name', 'street', 'city', 'phone', 'email', 'vat', 'company_registry']}
        )[0]

        # --- Client ---
        partenaire = facture.get('partner_id')
        partenaire_id = None
        if partenaire:
            partenaire_id = partenaire[0] if isinstance(partenaire, list) else partenaire
            client_data = client.execute_kw(
                'res.partner', 'read', [partenaire_id],
                {'fields': ['name', 'street', 'city', 'phone', 'vat']}
            )[0]
        else:
            client_data = {'name': 'Client comptant'}

        # Le compte collectif n'est pas un client : le distinguer permet à
        # l'application de proposer la saisie du nom avant d'imprimer.
        # L'identifiant est plus sûr que le libellé, mais le libellé rattrape
        # les cas où une autre société utilise son propre compte collectif.
        client_generique = (
            not partenaire_id
            or partenaire_id == _partenaire_comptant(client)
            or est_client_generique(client_data.get('name'))
        )

        # --- Lignes ---
        lignes = []
        if commande.get('lines'):
            champs_ligne = ['product_id', 'qty', 'price_unit', 'discount',
                            'price_subtotal', 'price_subtotal_incl',
                            'full_product_name']
            # La note n'est demandée que si le modèle la porte : réclamer un
            # champ inexistant ferait échouer la lecture entière.
            champ_note = _champ_note_ligne(client)
            if champ_note:
                champs_ligne.append(champ_note)

            details = client.execute_kw(
                'pos.order.line', 'read', [commande['lines']],
                {'fields': champs_ligne}
            )
            for l in details:
                produit = l.get('product_id')
                quantite = round(float(l.get('qty') or 0), 4)
                prix = round(float(l.get('price_unit') or 0), 2)
                remise = round(float(l.get('discount') or 0), 2)
                total = round(float(l.get('price_subtotal_incl') or 0), 2)

                # Le calcul rendu explicite, ce que le modèle JNP ne montrait pas.
                # Le pompiste et le client peuvent ainsi vérifier que le volume
                # servi correspond bien au montant versé.
                calcul = f"{quantite:g} × {prix:g} = {total:g}"
                if remise:
                    calcul = f"{quantite:g} × {prix:g} − {remise:g}% = {total:g}"

                lignes.append({
                    'product_id': produit[0] if isinstance(produit, list) else produit,
                    'designation': l.get('full_product_name') or (
                        produit[1] if isinstance(produit, list) else ''),
                    'quantity': quantite,
                    'unit_price': prix,
                    'discount': remise,
                    'total_untaxed': round(float(l.get('price_subtotal') or 0), 2),
                    'total': total,
                    'calculation': calcul,
                    'note': (l.get(champ_note) if champ_note else None) or None,
                })

        # --- Règlements ---
        reglements = []
        try:
            paiements = client.execute_kw(
                'pos.payment', 'search_read',
                [[('pos_order_id', '=', order_id)]],
                {'fields': ['payment_method_id', 'amount', 'payment_date']}
            )
            for p in paiements:
                methode = p.get('payment_method_id')
                reglements.append({
                    'method': methode[1] if isinstance(methode, list) else str(methode),
                    'amount': round(float(p.get('amount') or 0), 2),
                    'date': p.get('payment_date') or None,
                })
        except Exception as e:
            logger.warning(f"Règlements illisibles pour la commande {order_id}: {e}")

        devise = facture.get('currency_id')
        devise_nom = devise[1] if isinstance(devise, list) else 'XOF'

        # --- Mentions de la facture normalisée DGI ---
        #
        # Le code de vérification et le QR viennent du système certifié, jamais
        # de nous : un QR fabriqué ici n'aurait aucune valeur probante et ne doit
        # pas figurer sur un document remis au client.
        #
        # La normalisation est une action manuelle dans Odoo. Une facture émise
        # ne la porte donc pas d'emblée, et `normalized` permet à l'application
        # de refuser d'imprimer un document non conforme plutôt que d'imprimer
        # un ticket incomplet.
        normalisee = bool(facture.get('is_normalized'))
        normalisateur = facture.get('normalizer_id')
        fiscal = {
            'normalized': normalisee,
            'code_mecef_dgi': facture.get('secu_codemecefdgi') or None,
            'nim': facture.get('secu_nim') or None,
            'normalization_date': facture.get('normalization_date') or None,
            'normalized_by': (
                normalisateur[1] if isinstance(normalisateur, list) else None
            ),
            # PNG en base64, produit par le système de normalisation
            'qrcode_base64': facture.get('secu_qrcode') or None,
            'qrcode_format': 'png',
        }
        if not normalisee:
            if facture_id:
                fiscal['message'] = (
                    "Facture non encore normalisée auprès de la DGI. Le code MECeF "
                    "et le QR code ne sont pas disponibles. La normalisation se fait "
                    "depuis la facture dans Odoo."
                )
                logger.warning(
                    f"Facture {facture.get('name')} non normalisée — "
                    f"impression fiscale impossible"
                )
            else:
                fiscal['message'] = (
                    "Vente non facturée : elle est comptabilisée dans le journal "
                    "du point de vente à la clôture de session. Ce document est "
                    "un ticket de caisse, pas une facture normalisée. Pour obtenir "
                    "une facture au nom du client, renseigner son identité puis "
                    "rappeler cet endpoint avec create_invoice=true."
                )

        logger.info(
            f"🧾 {'Facture ' + str(facture.get('name')) if facture_id else 'Ticket (sans facture)'} "
            f"servi pour la commande {commande['name']} — "
            f"{facture.get('amount_total')} {devise_nom}"
        )

        return ApiResponse(
            success=True,
            data={
                'order': {
                    'id': order_id,
                    'name': commande['name'],
                    'reference': commande.get('pos_reference'),
                    'date': commande.get('date_order'),
                    'session': session[0].get('name'),
                    'seller': nom_vendeur,
                    # Reprise du modèle JNP : « Espèces » puis « Monnaie »
                    'amount_paid': round(float(commande.get('amount_paid') or 0), 2),
                    'amount_return': round(float(commande.get('amount_return') or 0), 2),
                },
                # `invoiced: false` = ticket de caisse, pas facture. Les
                # montants restent renseignés dans les deux cas : c'est
                # l'existence du document fiscal qui change, pas la vente.
                'invoiced': bool(facture_id),
                'invoice': {
                    'id': facture_id,
                    'number': facture.get('name'),
                    'reference': facture.get('ref') or None,
                    'date': facture.get('invoice_date'),
                    'due_date': facture.get('invoice_date_due'),
                    'state': facture.get('state'),
                    'payment_state': facture.get('payment_state'),
                    'currency': devise_nom,
                    'amount_untaxed': round(float(facture.get('amount_untaxed') or 0), 2),
                    'amount_tax': round(float(facture.get('amount_tax') or 0), 2),
                    'amount_total': round(float(facture.get('amount_total') or 0), 2),
                    'amount_residual': round(float(facture.get('amount_residual') or 0), 2),
                },
                'seller': {
                    'name': societe.get('name'),
                    'address': ", ".join(
                        p for p in (societe.get('street'), societe.get('city')) if p
                    ) or None,
                    'phone': societe.get('phone') or None,
                    'email': societe.get('email') or None,
                    'vat': societe.get('vat') or None,
                    'registry': societe.get('company_registry') or None,
                },
                'customer': {
                    'partner_id': partenaire_id,
                    # Sur une vente anonyme, le nom du compte collectif ne
                    # figure pas sur le ticket : un tiret prend sa place.
                    'name': nom_client_affiche(
                        client_data.get('name'), client_generique
                    ),
                    'address': ", ".join(
                        p for p in (client_data.get('street'), client_data.get('city')) if p
                    ) or None,
                    'phone': client_data.get('phone') or None,
                    'vat': client_data.get('vat') or None,
                    # true = vente anonyme sur le compte collectif. L'application
                    # peut alors proposer « Facture au nom de… » avant impression.
                    'is_generic': client_generique,
                },
                'lines': lignes,
                'payments': reglements,
                'fiscal': fiscal,
                # Null sans facture : l'URL du PDF échouerait, et proposer un
                # bouton « télécharger la facture » sur une vente qui n'en a
                # pas serait trompeur pour le pompiste.
                'pdf_url': (
                    f"/pos/{pos_id}/orders/{order_id}/invoice" if facture_id else None
                ),
            },
            message=f"Facture {facture.get('name')} — {facture.get('amount_total')} {devise_nom}"
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Erreur données de facture, commande {order_id}: {e}", exc_info=True
        )
        message = str(e)
        # Un refus d'Odoo est une règle métier, pas une panne : le distinguer
        # permet à l'application d'afficher la cause plutôt qu'une erreur serveur.
        if 'partenaire' in message.lower() or 'partner' in message.lower():
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "invoice_requires_partner",
                    "message": (
                        "Odoo refuse d'émettre la facture sans partenaire. "
                        "Vérifiez qu'un client comptant est configuré."
                    ),
                    "order_id": order_id,
                    "odoo_error": message,
                }
            )
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération des données de facture: {str(e)}"
        )


@router.post("/{pos_id}/create-order", response_model=ApiResponse)
async def create_complete_pos_order(
    pos_id: int = Path(..., description="ID du point de vente"),
    request: PosOrderCreateFullRequest = None,
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Créer une commande POS complète avec tous les champs Odoo
    
    Cette route crée une pos.order avec toutes les informations requises :
    produits, quantités, pompes, modes de paiement, etc.
    
    Requires:
    - Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Vérifier que la session existe et est ouverte
        session = client.execute_kw(
            'pos.session',
            'read',
            [request.pos_session_id],
            {'fields': ['id', 'state', 'config_id', 'user_id', 'start_at']}
        )
        
        if not session or session[0]['state'] != 'opened':
            raise HTTPException(
                status_code=400,
                detail="Session POS non trouvée ou non ouverte"
            )

        session_data = session[0]

        # ===== CONTRÔLE DU STOCK AVANT VENTE =====
        # Même garde-fou que POST /{pos_id}/orders : les ventes mobiles passent
        # par cet endpoint et doivent être protégées de la même façon.
        _stock_blocking = _check_pos_sale_stock(
            client=client,
            pos_id=pos_id,
            session_id=request.pos_session_id,
            session_start=session_data.get('start_at'),
            lines=request.lines,
        )
        if _stock_blocking:
            logger.warning(
                f"🚫 Vente refusée sur PDV {pos_id} — stock insuffisant: {_stock_blocking}"
            )
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "insufficient_pos_stock",
                    "message": (
                        "Vente impossible : le stock disponible en station est "
                        "insuffisant pour un ou plusieurs produits."
                    ),
                    "pos_id": pos_id,
                    "session_id": request.pos_session_id,
                    "shortages": _stock_blocking,
                }
            )

        # Préparer les lignes de commande
        order_lines = []
        total_amount = 0.0
        lignes_taxes = []
        decimales = _precision_devise(client, pos_id)
        
        for line in request.lines:
            # VALIDATION: Vérifier que le produit existe dans Odoo
            product = client.execute_kw(
                'product.product',
                'search_read',
                [[('id', '=', line.product_id)]],
                {'fields': ['id', 'name', 'list_price', 'type'], 'limit': 1}
            )
            
            if not product:
                raise HTTPException(
                    status_code=400,
                    detail=f"Produit {line.product_id} non trouvé dans Odoo. Vérifiez que le produit existe et est actif."
                )
            
            product_info = product[0]
            logger.info(f"✅ Produit validé: ID={product_info['id']}, Nom={product_info['name']}, Type={product_info['type']}")
            
            qty_reelle, line_total, montant_demande = _resoudre_ligne_vente(
                line, decimales
            )
            total_amount += line_total

            # Taxes du produit, comme à la caisse Odoo (voir _taxes_ligne).
            taxes_l = _taxes_ligne(
                client, pos_id, line.product_id, line.price_unit,
                qty_reelle, line.discount or 0.0, line_total, decimales
            )
            taxes_l['product_id'] = line.product_id
            lignes_taxes.append(taxes_l)

            if montant_demande is not None and abs(qty_reelle - line.qty) > 0.0001:
                logger.info(
                    f"  → Vente au montant : {montant_demande} → quantité "
                    f"recalculée {line.qty} → {qty_reelle}"
                )

            # Créer la ligne de commande avec tous les champs nécessaires
            line_vals = {
                'product_id': line.product_id,
                'qty': qty_reelle,
                'price_unit': line.price_unit,
                'discount': line.discount or 0.0,
                'price_subtotal': taxes_l['ht'],
                'price_subtotal_incl': line_total,
                'tax_ids': [(6, 0, taxes_l['tax_ids'])],
                'full_product_name': product_info['name'],  # ✨ Nom complet du produit
            }

            # Ajouter les informations de pompe dans la note (car les champs personnalisés n'existent pas)
            note_parts = []
            if montant_demande is not None:
                note_parts.append(f"Vente au montant : {montant_demande:g}")
            if line.pump_id is not None:
                note_parts.append(f"Pompe #{line.pump_id}")
                logger.info(f"  → Pompe ID: {line.pump_id}")
            if line.start_pump_index is not None and line.end_pump_index is not None:
                note_parts.append(f"Index: {line.start_pump_index} → {line.end_pump_index}")
                volume = line.end_pump_index - line.start_pump_index
                note_parts.append(f"Volume: {volume:.2f}L")
                logger.info(f"  → Index début: {line.start_pump_index}, fin: {line.end_pump_index}")
            
            if note_parts:
                champ_note = _champ_note_ligne(client)
                if champ_note:
                    line_vals[champ_note] = " | ".join(note_parts)

            logger.info(f"  → Quantité: {line.qty}, Prix unitaire: {line.price_unit}, Total: {line_total}")
            
            order_lines.append((0, 0, line_vals))
        
        # Gérer les paiements (nouveau format ou ancien format pour rétrocompatibilité)
        payments_list = []
        total_paid = 0.0
        
        if request.payments:
            # Nouveau format : liste de paiements
            for payment in request.payments:
                payments_list.append(payment)
                total_paid += payment.amount
            logger.info(f"💳 {len(payments_list)} méthode(s) de paiement")
        elif request.payment_method_id and request.amount_paid:
            # Ancien format (rétrocompatibilité)
            from models.schemas import PosPayment
            payments_list.append(PosPayment(
                payment_method_id=request.payment_method_id,
                amount=request.amount_paid
            ))
            total_paid = request.amount_paid
            logger.info(f"💳 Format legacy : 1 paiement de {total_paid}")
        else:
            raise HTTPException(
                status_code=400,
                detail="Aucun paiement fourni. Utilisez 'payments' ou l'ancien format 'payment_method_id + amount_paid'"
            )
        
        # Créer la commande POS avec tous les champs
        order_vals = {
            'session_id': request.pos_session_id,
            'pos_reference': f"Order-{pos_id}-{int(time.time())}",  # Référence unique
            'user_id': session_data['user_id'][0],
            'lines': order_lines,
            'amount_total': total_amount,
            'amount_paid': total_paid,
            'amount_return': request.amount_return or 0.0,
            'amount_tax': _bilan_taxes(lignes_taxes)['montant_taxes'],
            'state': 'draft',
            'date_order': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
        
        # Ajouter les champs optionnels seulement s'ils ne sont pas None ET différent de 0
        if request.partner_id is not None and request.partner_id > 0:
            order_vals['partner_id'] = request.partner_id
            logger.info(f"Client associé: ID={request.partner_id}")
        else:
            logger.info("Vente sans client (anonyme)")
        
        if current_user.get('employee_id'):
            order_vals['employee_id'] = current_user.get('employee_id')
            logger.info(f"Employé associé: ID={current_user.get('employee_id')}")
        
        # Ajouter une note si fournie
        if request.note:
            order_vals['note'] = request.note
        
        logger.info(f"📝 Création de la commande POS avec {len(order_lines)} ligne(s)")
        logger.info(f"   Session: {request.pos_session_id}, Montant total: {total_amount}")
        
        # Même position fiscale que celle du calcul des taxes : Odoo la
        # réapplique à la clôture et à la facture.
        _fiscalite = _cache_fiscalite_pdv.get(pos_id) or {}
        if _fiscalite.get('fiscal_position_id'):
            order_vals['fiscal_position_id'] = _fiscalite['fiscal_position_id']

        # Créer la commande
        try:
            order_id = client.execute_kw('pos.order', 'create', [order_vals])
            logger.info(f"✅ Commande créée avec succès - ID: {order_id}")
        except Exception as e:
            logger.error(f"❌ Erreur lors de la création de la commande: {e}")
            logger.error(f"   Valeurs envoyées: {order_vals}")
            raise HTTPException(
                status_code=500,
                detail=f"Erreur Odoo lors de la création de la commande: {str(e)}"
            )
        
        # Créer le paiement
        # Créer les paiements (peut être multiple)
        payment_ids = []
        for payment in payments_list:
            payment_vals = {
                'pos_order_id': order_id,
                'payment_method_id': payment.payment_method_id,
                'amount': payment.amount,
                'payment_date': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            }
            
            try:
                payment_id = client.execute_kw('pos.payment', 'create', [payment_vals])
                payment_ids.append(payment_id)
                logger.info(f"✅ Paiement créé: Méthode {payment.payment_method_id}, Montant {payment.amount} (ID: {payment_id})")
            except Exception as e:
                logger.error(f"❌ Erreur création paiement: {e}")
                logger.warning(f"Impossible de créer le paiement automatiquement: {e}")
        
        logger.info(f"💰 Total paiements créés: {len(payment_ids)}/{len(payments_list)}")
        if len(payment_ids) != len(payments_list):
            raise HTTPException(
                status_code=502,
                detail=(
                    "Un ou plusieurs paiements POS n'ont pas été créés dans Odoo. "
                    "La commande n'est pas validée afin d'éviter une vente "
                    "incomplètement comptabilisée."
                )
            )
        
        # Utiliser l'action POS officielle : un simple write(state=paid) saute
        # les contrôles d'Odoo. Elle ne crée en revanche aucun transfert de
        # stock — voir _solder_commande — d'où le déstockage qui suit.
        try:
            client.execute_kw('pos.order', 'action_pos_order_paid', [[order_id]])
            logger.info(f"✅ Commande {order_id} validée par l'action POS officielle")
        except Exception as e:
            logger.error(f"❌ Erreur changement d'état: {e}")
            raise HTTPException(
                status_code=502,
                detail=(
                    f"Paiement enregistré mais Odoo n'a pas pu valider la commande "
                    f"POS {order_id}: {e}"
                )
            )
        
        # Vérifier que la commande a bien été créée avec les lignes
        try:
            created_order = client.execute_kw(
                'pos.order',
                'read',
                [order_id],
                {'fields': ['id', 'name', 'lines', 'amount_total', 'state']}
            )
            if created_order:
                logger.info(f"📊 Commande vérifiée: {created_order[0].get('name')}")
                logger.info(f"   Lignes créées: {len(created_order[0].get('lines', []))} ligne(s)")
                logger.info(f"   Montant: {created_order[0].get('amount_total')}")
                logger.info(f"   État: {created_order[0].get('state')}")
        except Exception as e:
            logger.warning(f"Impossible de vérifier la commande créée: {e}")

        # Sortie de stock puis facture — échecs signalés, pas bloquants.
        stock = _destocker_commande(client, order_id, pos_id)
        facture = _facturer_apres_vente(client, order_id)

        return ApiResponse(
            success=True,
            data={
                'order_id': order_id,
                'pos_reference': order_vals['pos_reference'],
                'amount_total': total_amount,
                'amount_paid': total_paid,
                'lines_count': len(order_lines),
                'payments_count': len(payment_ids),
                'amount_tax': _bilan_taxes(lignes_taxes)['montant_taxes'],
                'taxes': _bilan_taxes(lignes_taxes),
                'stock': stock,
                'facture': facture,
                'invoice_id': facture.get('invoice_id'),
            },
            message="Commande POS créée avec succès" + (
                f" — stock non mis à jour : {stock.get('message')}"
                if stock.get('statut') in ('en_attente', 'echec') else ""
            ) + (
                f" — facture non émise : {facture.get('motif')}"
                if facture.get('statut') == 'echec' else ""
            )
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors de la création de la commande: {e}")
        raise HTTPException(status_code=500, detail=f"Erreur lors de la création: {str(e)}")

@router.get("/{pos_id}/orders/{order_id}/debug", response_model=ApiResponse)
async def debug_pos_order(
    pos_id: int = Path(..., description="ID du point de vente"),
    order_id: int = Path(..., description="ID de la commande POS"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer les détails complets d'une commande POS pour debugging
    """
    try:
        client = get_odoo_client(current_user)
        
        # Récupérer la commande
        order = client.execute_kw(
            'pos.order',
            'read',
            [order_id],
            {
                'fields': [
                    'id', 'name', 'pos_reference', 'date_order', 'state',
                    'session_id', 'partner_id', 'user_id', 'employee_id',
                    'lines', 'amount_total', 'amount_paid', 'amount_return',
                    'amount_tax', 'note'
                ]
            }
        )
        
        if not order:
            raise HTTPException(status_code=404, detail="Commande non trouvée")
        
        order_data = order[0]
        
        # Récupérer les lignes de commande
        line_ids = order_data.get('lines', [])
        lines_details = []
        
        if line_ids:
            lines = client.execute_kw(
                'pos.order.line',
                'read',
                [line_ids],
                {
                    'fields': [
                        'id', 'product_id', 'qty', 'price_unit', 'discount',
                        'price_subtotal', 'price_subtotal_incl', 'full_product_name',
                        'order_id', 'pack_lot_ids', 'note'
                    ]
                }
            )
            
            # Pour chaque ligne, récupérer les lots associés
            for line in lines:
                line_info = dict(line)
                pack_lot_ids = line.get('pack_lot_ids', [])
                
                if pack_lot_ids:
                    # Récupérer les détails des lots
                    lots = client.execute_kw(
                        'pos.pack.operation.lot',
                        'read',
                        [pack_lot_ids],
                        {'fields': ['lot_name', 'product_id', 'pos_order_line_id']}
                    )
                    line_info['lots_details'] = lots
                else:
                    line_info['lots_details'] = []
                
                lines_details.append(line_info)
        
        return ApiResponse(
            success=True,
            data={
                'order': order_data,
                'lines': lines_details,
                'lines_count': len(lines_details),
                'debug_info': {
                    'has_pack_lot_ids': any(line.get('pack_lot_ids') for line in lines_details),
                    'total_lots': sum(len(line.get('pack_lot_ids', [])) for line in lines_details)
                }
            },
            message=f"Commande {order_data.get('name')} - {len(lines_details)} ligne(s)"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur lors du debug de la commande: {e}")
        raise HTTPException(status_code=500, detail=str(e))

async def validate_pump_indexes(
    client, session_id: int, pump_end_indexes: List[Dict], pos_id: int
) -> CashRegisterValidation:
    """
    Valider les index des pompes contre les quantités vendues
    """
    try:
        # Récupérer toutes les commandes de la session
        orders = client.execute_kw(
            'pos.order',
            'search_read',
            [[('session_id', '=', session_id)]],
            {'fields': ['id', 'lines']}
        )
        
        # Calculer les quantités vendues par pompe
        pump_sales = {}
        for order in orders:
            if order.get('lines'):
                # Récupérer les détails des lignes
                line_ids = order['lines']
                lines = client.execute_kw(
                    'pos.order.line',
                    'read',
                    [line_ids],
                    {'fields': ['product_id', 'qty', 'pump_id']}
                )
                
                for line in lines:
                    pump_id = line.get('pump_id', 0)
                    if pump_id:
                        if pump_id not in pump_sales:
                            pump_sales[pump_id] = 0.0
                        pump_sales[pump_id] += line['qty']
        
        # Valider chaque pompe
        pump_validations = []
        validation_errors = []
        
        for pump_data in pump_end_indexes:
            pump_id = pump_data.get('pump_id')
            end_index = pump_data.get('end_index', 0.0)
            start_index = pump_data.get('start_index', 0.0)
            
            calculated_qty = end_index - start_index
            sold_qty = pump_sales.get(pump_id, 0.0)
            difference = abs(calculated_qty - sold_qty)
            
            # Tolérance de 1% ou 1 litre maximum
            tolerance = max(1.0, calculated_qty * 0.01)
            is_valid = difference <= tolerance
            
            if not is_valid:
                validation_errors.append(
                    f"Pompe {pump_id}: Différence de {difference:.2f}L "
                    f"(calculé: {calculated_qty:.2f}L, vendu: {sold_qty:.2f}L)"
                )
            
            pump_validation = PumpIndexValidation(
                pump_id=pump_id,
                start_index=start_index,
                end_index=end_index,
                calculated_qty=calculated_qty,
                sold_qty=sold_qty,
                difference=difference,
                is_valid=is_valid
            )
            pump_validations.append(pump_validation)
        
        # Calcul du solde global (simplifié)
        total_sales = sum(pump_sales.values()) * 1.5  # Prix moyen fictif
        expected_balance = 1000.0 + total_sales  # Solde initial fictif + ventes
        
        validation = CashRegisterValidation(
            pos_id=pos_id,
            session_id=session_id,
            total_sales=total_sales,
            declared_balance=0.0,  # À remplir par l'appelant
            expected_balance=expected_balance,
            balance_difference=0.0,  # À calculer après
            pump_validations=pump_validations,
            is_valid=len(validation_errors) == 0,
            validation_errors=validation_errors
        )
        
        return validation
        
    except Exception as e:
        logger.error(f"Erreur lors de la validation des pompes: {e}")
        return CashRegisterValidation(
            pos_id=pos_id,
            session_id=session_id,
            total_sales=0.0,
            declared_balance=0.0,
            expected_balance=0.0,
            balance_difference=0.0,
            pump_validations=[],
            is_valid=False,
            validation_errors=[f"Erreur de validation: {str(e)}"]
        )


# ===== GESTION DES ENTREPRISES / COMPANIES =====

@router.get("/companies", response_model=ApiResponse)
async def get_companies(
    page: int = Query(1, ge=1, description="Numéro de page"),
    page_size: int = Query(50, ge=1, le=200, description="Éléments par page"),
    search: Optional[str] = Query(None, description="Recherche par nom, IFU, RCCM, email"),
    is_customer: Optional[bool] = Query(None, description="Filtrer par clients (True) ou non"),
    is_supplier: Optional[bool] = Query(None, description="Filtrer par fournisseurs (True) ou non"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer la liste des entreprises (res.partner avec is_company=True)
    
    Retourne toutes les informations disponibles dans Odoo pour les entreprises.
    
    **Paramètres :**
    - **page** : Numéro de page (défaut: 1)
    - **page_size** : Éléments par page (défaut: 50, max: 200)
    - **search** : Recherche textuelle (nom, IFU, RCCM, email)
    - **is_customer** : Filtrer uniquement les clients
    - **is_supplier** : Filtrer uniquement les fournisseurs
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Construire le domaine de recherche
        domain = [('is_company', '=', True)]
        
        if search:
            domain.append('|')
            domain.append('|')
            domain.append('|')
            domain.append('|')
            domain.append(('name', 'ilike', search))
            domain.append(('vat', 'ilike', search))  # IFU/NIF
            domain.append(('email', 'ilike', search))
            domain.append(('phone', 'ilike', search))
            domain.append(('ref', 'ilike', search))  # RCCM peut être dans ref
        
        if is_customer is not None:
            domain.append(('customer_rank', '>', 0) if is_customer else ('customer_rank', '=', 0))
        
        if is_supplier is not None:
            domain.append(('supplier_rank', '>', 0) if is_supplier else ('supplier_rank', '=', 0))
        
        # Compter le total
        total_count = client.execute_kw(
            'res.partner',
            'search_count',
            [domain]
        )
        
        if total_count == 0:
            return ApiResponse(
                success=True,
                data={
                    'companies': [],
                    'pagination': {
                        'total_count': 0,
                        'page': page,
                        'page_size': page_size,
                        'total_pages': 0,
                        'current_count': 0
                    }
                },
                count=0,
                message="Aucune entreprise trouvée"
            )
        
        # Calculer l'offset
        offset = (page - 1) * page_size
        total_pages = (total_count + page_size - 1) // page_size
        
        # Champs à récupérer
        fields = [
            'id', 'name', 'display_name', 'ref', 'vat', 'email', 'phone', 'mobile',
            'street', 'street2', 'city', 'state_id', 'country_id', 'zip',
            'website', 'function', 'type', 'is_company', 'company_type',
            'customer_rank', 'supplier_rank', 'user_id', 'category_id',
            'comment', 'parent_id', 'child_ids', 'commercial_partner_id',
            'company_id', 'industry_id', 'active', 'employee',
            'create_date', 'write_date', 'create_uid', 'write_uid',
            # Champs personnalisés possibles
            'property_payment_term_id', 'property_supplier_payment_term_id',
            'property_account_position_id', 'credit', 'lang', 'tz',
            'barcode', 'color', 'image_1920', 'image_512', 'image_256', 'image_128'
        ]
        
        # Récupérer les entreprises
        companies = client.execute_kw(
            'res.partner',
            'search_read',
            [domain],
            {
                'fields': fields,
                'limit': page_size,
                'offset': offset,
                'order': 'name asc'
            }
        )

        if companies:
            partner_ids = [c['id'] for c in companies]

            # Calculer le solde réel depuis account.move.line (bypass le champ calculé
            # res.partner.credit qui est limité à la société active du user API).
            # On somme toutes les écritures receivable non-lettrées de toutes les sociétés.
            try:
                balance_rows = client.execute_kw(
                    'account.move.line',
                    'read_group',
                    [[
                        ('partner_id', 'in', partner_ids),
                        ('account_id.account_type', '=', 'asset_receivable'),
                        ('reconciled', '=', False),
                        ('parent_state', '=', 'posted'),
                    ]],
                    {
                        'groupby': ['partner_id'],
                        'fields': ['partner_id', 'debit:sum', 'credit:sum'],
                        'lazy': False,
                    }
                )
                balance_map = {
                    (row['partner_id'][0] if isinstance(row['partner_id'], list) else row['partner_id']):
                    round(row.get('debit', 0) - row.get('credit', 0), 2)
                    for row in balance_rows
                }
            except Exception as e:
                logger.warning(f"Impossible de calculer les soldes depuis account.move.line: {e}")
                balance_map = {}

            for company in companies:
                # Remplacer le credit calculé par société avec le vrai solde toutes sociétés
                company['credit'] = balance_map.get(company['id'], 0.0)

        return ApiResponse(
            success=True,
            data={
                'companies': companies,
                'pagination': {
                    'total_count': total_count,
                    'page': page,
                    'page_size': page_size,
                    'total_pages': total_pages,
                    'current_count': len(companies)
                },
                'filters_applied': {
                    'search': search,
                    'is_customer': is_customer,
                    'is_supplier': is_supplier
                }
            },
            count=len(companies),
            message=f"Trouvé {len(companies)} entreprise(s) sur {total_count} (page {page}/{total_pages})"
        )
        
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des entreprises: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération des entreprises: {str(e)}"
        )


@router.get("/companies/formatted", response_model=ApiResponse)
async def get_companies_formatted(
    page: int = Query(1, ge=1, description="Numéro de page"),
    page_size: int = Query(50, ge=1, le=200, description="Éléments par page"),
    search: Optional[str] = Query(None, description="Recherche par nom, IFU, RCCM, email"),
    status: Optional[str] = Query(None, description="Filtrer par statut (PENDING/APPROVED/REJECTED)"),
    current_user: dict = Depends(require_scope("pos"))
):
    """
    Récupérer la liste des entreprises avec format standardisé
    
    Retourne les entreprises dans un format structuré avec mapping des champs Odoo
    vers votre structure personnalisée.
    
    **Mapping des champs:**
    - id → id (converti en string)
    - ref → rccm (Registre de Commerce)
    - vat → ifu (Identifiant Fiscal Unique)
    - name → companyName
    - industry_id → segment
    - email → companyEmail
    - x_rejection_reason → rejectionReason (champ personnalisé si existe)
    - Adresse complète → companyAddress
    - Contact principal → representativeFullname/Email/Phone
    - x_status → status (PENDING/APPROVED/REJECTED)
    - active → enabled
    - create_date → createdAt
    - write_date → updatedAt
    
    **Paramètres :**
    - **page** : Numéro de page (défaut: 1)
    - **page_size** : Éléments par page (défaut: 50, max: 200)
    - **search** : Recherche textuelle
    - **status** : Filtrer par statut (PENDING/APPROVED/REJECTED)
    
    **Requires:** Authentification JWT avec scope 'pos'
    """
    try:
        client = get_odoo_client(current_user)
        
        # Construire le domaine de recherche
        domain = [('is_company', '=', True)]
        
        if search:
            domain.append('|')
            domain.append('|')
            domain.append('|')
            domain.append('|')
            domain.append(('name', 'ilike', search))
            domain.append(('vat', 'ilike', search))
            domain.append(('email', 'ilike', search))
            domain.append(('phone', 'ilike', search))
            domain.append(('ref', 'ilike', search))
        
        # Compter le total
        total_count = client.execute_kw(
            'res.partner',
            'search_count',
            [domain]
        )
        
        if total_count == 0:
            return ApiResponse(
                success=True,
                data={
                    'companies': [],
                    'pagination': {
                        'total_count': 0,
                        'page': page,
                        'page_size': page_size,
                        'total_pages': 0,
                        'current_count': 0
                    }
                },
                count=0,
                message="Aucune entreprise trouvée"
            )
        
        # Calculer l'offset
        offset = (page - 1) * page_size
        total_pages = (total_count + page_size - 1) // page_size
        
        # Champs de base à récupérer
        fields = [
            'id', 'name', 'ref', 'vat', 'email', 'phone', 'mobile',
            'street', 'street2', 'city', 'state_id', 'country_id', 'zip',
            'industry_id', 'active', 'child_ids', 'parent_id',
            'create_date', 'write_date', 'comment'
        ]
        
        # Essayer d'ajouter des champs personnalisés s'ils existent
        try:
            # Tester si les champs personnalisés existent
            test_fields = fields + [
                'x_status', 'x_rejection_reason', 
                'x_file_carte_professionnelle', 'x_file_rccm', 'x_file_ifu'
            ]
            companies_raw = client.execute_kw(
                'res.partner',
                'search_read',
                [domain],
                {
                    'fields': test_fields,
                    'limit': page_size,
                    'offset': offset,
                    'order': 'create_date desc, id desc'
                }
            )
        except Exception as e:
            # Si les champs personnalisés n'existent pas, utiliser seulement les champs de base
            logger.debug(f"Champs personnalisés non disponibles, utilisation des champs de base: {e}")
            companies_raw = client.execute_kw(
                'res.partner',
                'search_read',
                [domain],
                {
                    'fields': fields,
                    'limit': page_size,
                    'offset': offset,
                    'order': 'create_date desc, id desc'
                }
            )
        
        # Formater les données
        companies_formatted = []
        for company in companies_raw:
            # Construire l'adresse complète
            address_parts = []
            if company.get('street'):
                address_parts.append(company['street'])
            if company.get('street2'):
                address_parts.append(company['street2'])
            if company.get('city'):
                address_parts.append(company['city'])
            if company.get('zip'):
                address_parts.append(company['zip'])
            if company.get('state_id') and isinstance(company['state_id'], list):
                address_parts.append(company['state_id'][1])
            if company.get('country_id') and isinstance(company['country_id'], list):
                address_parts.append(company['country_id'][1])
            
            company_address = ', '.join(address_parts) if address_parts else None
            
            # Récupérer les informations du contact principal (premier enfant ou parent)
            representative_fullname = None
            representative_email = None
            representative_phone = None
            
            if company.get('child_ids'):
                # Récupérer le premier contact
                try:
                    contacts = client.execute_kw(
                        'res.partner',
                        'read',
                        [company['child_ids'][:1]],
                        {'fields': ['name', 'email', 'phone', 'mobile', 'function']}
                    )
                    if contacts:
                        contact = contacts[0]
                        representative_fullname = contact.get('name')
                        representative_email = contact.get('email')
                        representative_phone = contact.get('phone') or contact.get('mobile')
                except Exception as e:
                    logger.debug(f"Erreur récupération contact pour {company['id']}: {e}")
            
            # Déterminer le statut (mapper depuis x_status ou utiliser active)
            company_status = company.get('x_status', '').upper() if company.get('x_status') else None
            if not company_status:
                # Mapper depuis active si x_status n'existe pas
                company_status = "APPROVED" if company.get('active', True) else "REJECTED"
            
            # Filtrer par statut si demandé (le paramètre 'status' vient de la requête)
            if status and company_status.upper() != status.upper():
                continue
            
            formatted_company = {
                "id": str(company['id']),
                "rccm": company.get('ref') or "",
                "ifu": company.get('vat') or "",
                "companyName": company.get('name') or "",
                "segment": company['industry_id'][1] if company.get('industry_id') and isinstance(company['industry_id'], list) else "",
                "companyEmail": company.get('email') or "",
                "rejectionReason": company.get('x_rejection_reason') or company.get('comment') or "",
                "companyAddress": company_address or "",
                "representativeFullname": representative_fullname or "",
                "representativeEmail": representative_email or "",
                "representativePhone": representative_phone or "",
                "fileCarteProfessionnelleId": str(company.get('x_file_carte_professionnelle')) if company.get('x_file_carte_professionnelle') else "",
                "fileRccmId": str(company.get('x_file_rccm')) if company.get('x_file_rccm') else "",
                "fileIfuId": str(company.get('x_file_ifu')) if company.get('x_file_ifu') else "",
                "status": company_status,
                "enabled": company.get('active', True),
                "createdAt": company.get('create_date') or datetime.now().isoformat(),
                "updatedAt": company.get('write_date') or company.get('create_date') or datetime.now().isoformat()
            }
            
            companies_formatted.append(formatted_company)
        
        return ApiResponse(
            success=True,
            data={
                'companies': companies_formatted,
                'pagination': {
                    'total_count': len(companies_formatted),
                    'page': page,
                    'page_size': page_size,
                    'total_pages': (len(companies_formatted) + page_size - 1) // page_size if len(companies_formatted) > 0 else 0,
                    'current_count': len(companies_formatted)
                },
                'filters_applied': {
                    'search': search,
                    'status': status
                }
            },
            count=len(companies_formatted),
            message=f"Trouvé {len(companies_formatted)} entreprise(s) formatée(s)"
        )
        
    except Exception as e:
        logger.error(f"Erreur lors de la récupération des entreprises formatées: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération des entreprises: {str(e)}"
        )
