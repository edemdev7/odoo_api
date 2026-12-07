#!/usr/bin/env python3
"""
Verifie que les ecritures comptables passees respectent le schema du comptable.

Controle, ecriture par ecriture :

  - l'equilibre debit / credit ;
  - les comptes employes, au regard du schema de novembre 2026 et des
    arbitrages du comptable (4431 et non 4431200, 411100/411300 et non
    4111000, TS logee dans un compte de vente) ;
  - la presence de TVA sur les ventes taxables — c'est le controle qui
    compte : jusqu'au 27/11/2026, les ventes de carburant passees par
    l'API sortaient sans aucune taxe, `compute_all` etant inutilisable
    en XML-RPC sur une taxe de groupe ;
  - l'apparition de comptes que le comptable a explicitement ecartes.

AUCUNE DEPENDANCE : stdlib uniquement.

Usage :
    cd ~/Documents/projects/odoo_api
    python scripts/verif_ecritures.py                     # 7 derniers jours
    python scripts/verif_ecritures.py --jours 30
    python scripts/verif_ecritures.py --session 32662
    python scripts/verif_ecritures.py --move 1021549
    python scripts/verif_ecritures.py --pos 32 --jours 15
"""

import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _odoo_direct import connexion  # noqa: E402

LARGEUR = 100

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except AttributeError:
    pass

# ---------------------------------------------------------------------------
# Le schema, tel qu'arbitre par le comptable de JNP (novembre 2026).
# ---------------------------------------------------------------------------

VENTE = {
    '7011101': "Vente gasoil",
    '7011201': "Vente essence",
    '7011100': "Vente gasoil (taxe specifique)",
    '7011200': "Vente essence (taxe specifique)",
    '7011501': "Vente butane / recharge gaz",
    '7011400': "Vente lubrifiants",
    '7011504': "Vente bouteilles vides",
    '7011505': "Vente accessoires gaz",
}
TVA = {'4431', '443100'}
ASAS = {'4478209'}
CLIENT = {'411100', '411300'}
AVANCE = {'419101', '4191300'}
TRESORERIE = {'57211', '5731101', '5522101', '5522102'}

# Comptes que le comptable a ecartes, ou qui signalent une configuration
# restee en arriere. Leur presence est une anomalie, pas une surprise.
ECARTES = {
    '4431200': "ecarte par le comptable : la TVA va sur 4431",
    '4431000': "n'existe pas dans la base : 4431 fait foi",
    '4111000': "remplace par 411100 (client precise) ou 411300 (par defaut)",
    '570001': "paiements en suspens : les reglements doivent atteindre un compte de tresorerie",
}


def titre(t):
    print()
    print("=" * LARGEUR)
    print(t)
    print("=" * LARGEUR)


def m2o(v, defaut='—'):
    return v[1] if isinstance(v, list) and v else defaut


def m2o_id(v):
    return v[0] if isinstance(v, list) and v else (v or None)


def famille(code: str) -> str:
    """Role du compte dans le schema."""
    if code in VENTE:
        return 'vente'
    if code in TVA:
        return 'tva'
    if code in ASAS:
        return 'asas'
    if code in CLIENT:
        return 'client'
    if code in AVANCE:
        return 'avance'
    if code in TRESORERIE:
        return 'tresorerie'
    return 'autre'


# Drapeaux sans valeur : ne pas consommer l'argument qui les suit.
DRAPEAUX = {'tout'}


def lire_arguments(argv):
    opt = {'jours': 7}
    i = 0
    while i < len(argv):
        a = argv[i]
        if '=' in a:
            cle, val = a.split('=', 1)
        else:
            cle = a
            if cle.lstrip('-') in DRAPEAUX:
                val = True
            else:
                val = argv[i + 1] if i + 1 < len(argv) else None
                i += 1
        opt[cle.lstrip('-')] = val
        i += 1
    return opt


def analyser_ecriture(appel, move, anomalies):
    """Affiche une ecriture et releve ses ecarts au schema."""
    lignes = appel('account.move.line', 'search_read',
                   [[('move_id', '=', move['id'])]],
                   {'fields': ['account_id', 'name', 'debit', 'credit',
                               'partner_id', 'tax_line_id'],
                    'limit': 200})

    comptes = appel('account.account', 'read',
                    [list({m2o_id(l['account_id']) for l in lignes if l.get('account_id')})],
                    {'fields': ['id', 'code', 'name']})
    code_de = {c['id']: c['code'] for c in comptes}

    debit = sum(float(l['debit'] or 0) for l in lignes)
    credit = sum(float(l['credit'] or 0) for l in lignes)

    print(f"\n  {move['name']}  ({move.get('date')}, journal {m2o(move.get('journal_id'))}, "
          f"{move.get('state')})")
    print(f"  {'Compte':<10} {'Role':<11} {'Libelle':<36} {'Debit':>11} {'Credit':>11}")
    print("  " + "-" * (LARGEUR - 4))

    roles = {}
    for l in lignes:
        code = code_de.get(m2o_id(l.get('account_id')), '?')
        role = famille(code)
        roles.setdefault(role, 0.0)
        roles[role] += float(l['credit'] or 0) + float(l['debit'] or 0)
        marque = ''
        if code in ECARTES:
            marque = '  <<<'
        elif role == 'autre':
            marque = '  <<< hors schema'
        print(f"  {code:<10} {role:<11} {(l.get('name') or '')[:36]:<36} "
              f"{float(l['debit'] or 0):>11,.0f} {float(l['credit'] or 0):>11,.0f}{marque}")

        if code in ECARTES:
            anomalies.append(f"{move['name']} : compte {code} — {ECARTES[code]}")
        elif role == 'autre':
            anomalies.append(f"{move['name']} : compte {code} hors schema")

    # --- Equilibre ---
    if abs(debit - credit) > 0.5:
        print(f"  {'':<10} {'':<11} {'DESEQUILIBRE':<36} {debit:>11,.0f} {credit:>11,.0f}")
        anomalies.append(f"{move['name']} : desequilibre {debit:,.0f} / {credit:,.0f}")

    # --- Le controle principal : une vente taxable porte-t-elle sa TVA ? ---
    a_vente = roles.get('vente', 0) > 0
    a_tva = roles.get('tva', 0) > 0
    a_avance = roles.get('avance', 0) > 0

    if a_vente and not a_tva and not a_avance:
        print(f"\n      >>> VENTE SANS TVA — {roles.get('vente', 0):,.0f} de chiffre "
              f"d'affaires sans aucune ligne de taxe")
        anomalies.append(
            f"{move['name']} : vente de {roles.get('vente', 0):,.0f} sans TVA")
    elif a_vente and a_tva:
        # Pas de taux affiché : sur le carburant, les comptes de vente
        # reçoivent aussi la taxe spécifique, et le rapport TVA / comptes de
        # vente ne serait donc pas un taux de TVA.
        print(f"\n      TVA {roles['tva']:,.0f} · ASAS {roles.get('asas', 0):,.0f} "
              f"· comptes de vente {roles['vente']:,.0f} (taxe spécifique incluse)")


def main():
    opt = lire_arguments(sys.argv[1:])
    appel = connexion()

    domaine = [('state', '=', 'posted')]
    if opt.get('move'):
        domaine = [('id', '=', int(opt['move']))]
        intitule = f"ecriture {opt['move']}"
    elif opt.get('session'):
        sess = appel('pos.session', 'read', [[int(opt['session'])]],
                     {'fields': ['name', 'move_id']})
        if not sess:
            raise SystemExit(f"Session {opt['session']} introuvable.")
        move_id = m2o_id(sess[0].get('move_id'))
        if not move_id:
            raise SystemExit(f"La session {sess[0]['name']} n'a aucune ecriture.")
        domaine = [('id', '=', move_id)]
        intitule = f"session {sess[0]['name']}"
    else:
        depuis = (datetime.now() - timedelta(days=int(opt['jours']))
                  ).strftime('%Y-%m-%d')

        if 'tout' in opt:
            # Tout le grand livre. A n'utiliser qu'en connaissance de cause :
            # les ecritures de banque, de paie et d'achat de JNP remonteront
            # toutes en « hors schema », ce qui n'a aucun sens — elles ne
            # viennent pas de la passerelle.
            domaine.append(('date', '>=', depuis))
            intitule = f"{opt['jours']} derniers jours, TOUT le grand livre"
        else:
            # Perimetre par defaut : les seules ecritures que la passerelle
            # produit. Cloture de session, factures de ventes comptoir,
            # factures de rechargement TVPASS.
            ids = set()

            dom_sessions = [('start_at', '>=', depuis)]
            if opt.get('pos'):
                dom_sessions.append(('config_id', '=', int(opt['pos'])))
            for s in appel('pos.session', 'search_read', [dom_sessions],
                           {'fields': ['move_id'], 'limit': 200}):
                if s.get('move_id'):
                    ids.add(m2o_id(s['move_id']))

            dom_orders = [('date_order', '>=', depuis),
                          ('account_move', '!=', False)]
            if opt.get('pos'):
                dom_orders.append(('session_id.config_id', '=', int(opt['pos'])))
            for o in appel('pos.order', 'search_read', [dom_orders],
                           {'fields': ['account_move'], 'limit': 300}):
                if o.get('account_move'):
                    ids.add(m2o_id(o['account_move']))

            # Factures de rechargement : elles naissent d'un bon de commande
            # dont le numero commence par OVT.
            if not opt.get('pos'):
                for m in appel('account.move', 'search_read',
                               [[('invoice_origin', '=like', 'OVT%'),
                                 ('date', '>=', depuis),
                                 ('state', '=', 'posted')]],
                               {'fields': ['id'], 'limit': 200}):
                    ids.add(m['id'])

            if not ids:
                raise SystemExit(
                    "Aucune ecriture de la passerelle sur la periode.\n"
                    "Utiliser --tout pour examiner l'ensemble du grand livre."
                )
            domaine = [('id', 'in', sorted(ids))]
            intitule = (f"ecritures de la passerelle, {opt['jours']} jours"
                        + (f", PDV {opt['pos']}" if opt.get('pos') else ""))

    moves = appel('account.move', 'search_read', [domaine],
                  {'fields': ['id', 'name', 'date', 'journal_id', 'state',
                              'move_type', 'amount_total'],
                   'order': 'date desc, id desc', 'limit': 40})

    titre(f"ECRITURES EXAMINEES — {intitule} : {len(moves)}")
    if not moves:
        print("  Aucune ecriture.")
        return

    anomalies = []
    for move in moves:
        analyser_ecriture(appel, move, anomalies)

    titre(f"ANOMALIES — {len(anomalies)}")
    if not anomalies:
        print("  Aucune. Les ecritures examinees respectent le schema.")
    else:
        vus = set()
        for a in anomalies:
            if a not in vus:
                print(f"  - {a}")
                vus.add(a)

    titre("RAPPEL DU SCHEMA")
    print("""
  Vente       7011101 gasoil · 7011201 essence · 7011501 recharge gaz
              7011400 lubrifiants · 7011504 bouteilles vides · 7011505 accessoires
              7011100 / 7011200 recoivent la taxe specifique
  TVA         4431
  ASAS        4478209
  Client      411300 par defaut, 411100 si le client est precise
  Avances     419101 (JNP PASS, TV) · 4191300 (promoteurs)
  Tresorerie  57211 caisses · 5522101 KKiaPay station · 5522102 KKiaPay recharges

  Ecartes     4431200, 4431000, 4111000 — et 570001, qui signale un reglement
              resté en suspens au lieu d'atteindre un compte de tresorerie.
""")


if __name__ == '__main__':
    main()
