"""Controles purs : une coherence arithmetique ne certifie pas une extraction."""
import math
from decimal import Decimal, localcontext

TOLERANCE = Decimal('0.03')
BASES = (('HT', 'prix_unitaire_ht', 'montant_ht'),
         ('TTC', 'prix_unitaire_ttc', 'montant_ttc'),
         ('GENERIQUE', 'prix_unitaire', 'montant'))


def _nombre(value):
    return type(value) in (int, float) and (type(value) is int or math.isfinite(value))


def _controle(code, champ, valeurs, operation):
    resultat = dict(code=code, champ=champ, etat='non_verifiable',
                    valeurs={k: v if _nombre(v) else None for k, v in valeurs.items()},
                    valeur_attendue=None, ecart=None, tolerance=float(TOLERANCE))
    if not all(_nombre(v) for v in valeurs.values()):
        return resultat
    nombres = [Decimal(str(v)) for v in valeurs.values()]
    with localcontext() as contexte:
        contexte.prec = max(50, sum(len(n.as_tuple().digits) + abs(n.as_tuple().exponent) for n in nombres) + 10)
        attendu = operation(nombres[0], nombres[1])
        ecart = abs(nombres[2] - attendu)
        try:
            sorties = float(attendu), float(ecart)
        except OverflowError:
            return resultat
        if not all(math.isfinite(v) for v in sorties):
            return resultat
        resultat.update(valeur_attendue=sorties[0], ecart=sorties[1],
                        etat='coherent' if ecart <= TOLERANCE else 'a_verifier')
    return resultat


def valider_calculs(document):
    """Trois controles par ligne et un controle des totaux ; aucune mutation.

    Seuls les nombres JSON finis sont exploitables, y compris zero et les negatifs.
    Les textes et booleens ne sont pas convertis. Ecart absolu, sans arrondi
    intermediaire. Les entrees non exploitables sont representees par null.
    Aucun rapprochement de la somme des articles avec le total du document.
    """
    resultats = []
    lignes = document.get('lignes', [])
    if not isinstance(lignes, list):
        lignes = []
    for index, ligne in enumerate(lignes):
        ligne = ligne if isinstance(ligne, dict) else {}
        for base, prix, montant in BASES:
            resultats.append(_controle(
                'LIGNE_QUANTITE_PRIX_' + base, f'lignes.{index}.{montant}',
                {k: ligne.get(k) for k in ('quantite', prix, montant)},
                lambda q, p: q * p))
    resultats.append(_controle(
        'TOTAL_HT_TVA_TTC', 'total_ttc',
        {k: document.get(k) for k in ('total_ht', 'montant_tva', 'total_ttc')},
        lambda ht, tva: ht + tva))
    return resultats


TAUX_TVA_MAROC = (Decimal('0'), Decimal('7'), Decimal('10'), Decimal('14'), Decimal('20'))
TOLERANCE_SOMME_LIGNES = Decimal('0.05')


def _vers_decimal_souple(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return Decimal(str(value))
    if isinstance(value, str):
        s = value.strip().replace(' ', '').replace(',', '.')
        if not s:
            return None
        try:
            d = Decimal(s)
            return d if d.is_finite() else None
        except Exception:
            return None
    return None


def controles_comptables_avances(document):
    """Controles metier marocains complementaires (sans muter le document ni casser valider_calculs).

    Verifie :
    - Rapprochement somme des lignes HT / TTC vs totaux du document.
    - Coherence du taux TVA (HT * taux / 100 = TVA) et barème légal marocain (0, 7, 10, 14, 20 %).
    - Coherence calendaire (date_echeance >= date_facture).
    - Format des identifiants ICE marocains (15 chiffres).
    """
    from datetime import date as _date
    import re as _re

    if not isinstance(document, dict):
        return {'controles': [], 'alertes': []}

    controles = []
    alertes = []
    lignes = document.get('lignes') if isinstance(document.get('lignes'), list) else []

    # 1. Rapprochement somme des lignes HT vs total_ht (et TTC vs total_ttc)
    for code, champ_ligne, champ_total, libelle in (
        ('SOMME_LIGNES_HT', 'montant_ht', 'total_ht', 'HT'),
        ('SOMME_LIGNES_TTC', 'montant_ttc', 'total_ttc', 'TTC'),
    ):
        total_doc = _vers_decimal_souple(document.get(champ_total))
        valeurs_lignes = [_vers_decimal_souple(l.get(champ_ligne)) for l in lignes if isinstance(l, dict)]
        if total_doc is not None and valeurs_lignes and all(v is not None for v in valeurs_lignes):
            somme = sum(valeurs_lignes, Decimal('0'))
            ecart = abs(somme - total_doc)
            coherent = ecart <= TOLERANCE_SOMME_LIGNES
            controles.append(dict(
                code=code,
                champ=champ_total,
                etat='coherent' if coherent else 'a_verifier',
                somme_lignes=float(somme),
                total_document=float(total_doc),
                ecart=float(ecart),
                tolerance=float(TOLERANCE_SOMME_LIGNES),
            ))
            if not coherent:
                alertes.append(
                    f'Somme des lignes {libelle} ({somme:.2f}) différente du total {libelle} ({total_doc:.2f}) — écart de {ecart:.2f} (remise, frais ou ligne manquante ?).'
                )

    # 2. Verification TVA (calcul HT * taux et barème marocain 0/7/10/14/20 %)
    ht = _vers_decimal_souple(document.get('total_ht'))
    tva = _vers_decimal_souple(document.get('montant_tva'))
    taux = _vers_decimal_souple(document.get('taux_tva'))
    if ht is not None and tva is not None and ht > Decimal('0'):
        taux_effectif = (tva * Decimal('100') / ht).quantize(Decimal('0.01'))
        if taux is not None:
            tva_attendue = (ht * taux / Decimal('100')).quantize(Decimal('0.01'))
            ecart_tva = abs(tva - tva_attendue)
            ok_calcul = ecart_tva <= TOLERANCE_SOMME_LIGNES
            controles.append(dict(
                code='COHERENCE_TAUX_TVA',
                champ='montant_tva',
                etat='coherent' if ok_calcul else 'a_verifier',
                taux_declare=float(taux),
                taux_effectif=float(taux_effectif),
                tva_attendue=float(tva_attendue),
                ecart=float(ecart_tva),
            ))
            if not ok_calcul:
                alertes.append(
                    f'TVA déclarée ({tva:.2f}) incohérente avec {taux}% de {ht:.2f} HT (attendu {tva_attendue:.2f}).'
                )
        devise = str(document.get('devise') or '').strip().upper()
        if devise in ('', 'MAD', 'DH', 'DHS'):
            ecart_bareme = min(abs(taux_effectif - b) for b in TAUX_TVA_MAROC)
            dans_bareme = ecart_bareme <= Decimal('0.25')
            controles.append(dict(
                code='BAREME_TVA_MAROC',
                champ='taux_tva',
                etat='coherent' if dans_bareme else 'a_verifier',
                taux_effectif=float(taux_effectif),
                bareme_legal=[int(b) for b in TAUX_TVA_MAROC],
            ))
            if not dans_bareme:
                alertes.append(
                    f'Taux de TVA implicite ({taux_effectif} %) hors barème standard marocain (0 %, 7 %, 10 %, 14 %, 20 %) — possible facture multi-taux ou erreur OCR.'
                )

    # 3. Coherence des dates (date_echeance >= date_facture)
    date_f_raw = document.get('date_facture') or document.get('date')
    date_e_raw = document.get('date_echeance')
    if isinstance(date_f_raw, str) and isinstance(date_e_raw, str):
        try:
            df = _date.fromisoformat(date_f_raw.strip()[:10])
            de = _date.fromisoformat(date_e_raw.strip()[:10])
            ok_dates = de >= df
            controles.append(dict(
                code='COHERENCE_DATES',
                champ='date_echeance',
                etat='coherent' if ok_dates else 'a_verifier',
                date_facture=df.isoformat(),
                date_echeance=de.isoformat(),
            ))
            if not ok_dates:
                alertes.append(
                    f"Date d'échéance ({de.isoformat()}) antérieure à la date de facture ({df.isoformat()})."
                )
        except ValueError:
            pass

    # 4. Verification format ICE marocain (15 chiffres)
    for champ_ice, role in (('ice_fournisseur', 'fournisseur'), ('ice_client', 'client')):
        val = document.get(champ_ice)
        if isinstance(val, str) and val.strip():
            propre = _re.sub(r'\s+', '', val)
            ok_ice = bool(_re.fullmatch(r'\d{15}', propre))
            controles.append(dict(
                code='FORMAT_ICE_' + role.upper(),
                champ=champ_ice,
                etat='coherent' if ok_ice else 'a_verifier',
                valeur=val,
            ))
            if not ok_ice:
                alertes.append(f'ICE {role} ({val}) non conforme au format marocain à 15 chiffres.')

    return {'controles': controles, 'alertes': alertes}
