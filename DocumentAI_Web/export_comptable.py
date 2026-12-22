"""Exports comptables FR/AR (CSV UTF-8 BOM et Excel .xlsx multi-onglets)."""

from __future__ import annotations

import csv
import io
import re
import zipfile
from decimal import Decimal, InvalidOperation
from typing import Any
from xml.sax.saxutils import escape

_XML_INTERDITS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

COLONNES_FACTURES: tuple[tuple[str, str, bool], ...] = (
    ("id", "ID", True),
    ("numero_document", "Numéro document", False),
    ("type_document", "Type", False),
    ("fournisseur", "Fournisseur", False),
    ("ice_fournisseur", "ICE Fournisseur", False),
    ("client", "Client", False),
    ("ice_client", "ICE Client", False),
    ("date_facture", "Date facture", False),
    ("date_echeance", "Échéance", False),
    ("devise", "Devise", False),
    ("total_ht", "Total HT", True),
    ("montant_tva", "TVA", True),
    ("total_ttc", "Total TTC", True),
    ("total_document", "Total (base non précisée)", True),
    ("statut", "Statut", False),
)

COLONNES_LIGNES: tuple[tuple[str, str, bool], ...] = (
    ("facture_id", "Facture ID", True),
    ("numero_document", "Numéro document", False),
    ("fournisseur", "Fournisseur", False),
    ("date_facture", "Date facture", False),
    ("numero_ligne", "Ligne", True),
    ("designation", "Désignation", False),
    ("quantite", "Quantité", True),
    ("unite", "Unité", False),
    ("prix_unitaire_ht", "PU HT", True),
    ("montant_ht", "Montant HT", True),
    ("prix_unitaire_ttc", "PU TTC", True),
    ("montant_ttc", "Montant TTC", True),
    ("prix_unitaire", "PU", True),
    ("montant", "Montant", True),
    ("taux_tva", "TVA (%)", True),
    ("devise", "Devise", False),
    ("page", "Page", True),
)


def _nettoyer_xml(texte: Any) -> str:
    if texte is None:
        return ""
    return _XML_INTERDITS.sub("", str(texte))


def _vers_nombre_excel(valeur: Any) -> str | None:
    if valeur is None or isinstance(valeur, bool):
        return None
    brut = str(valeur).strip().replace(",", ".")
    if not brut:
        return None
    try:
        dec = Decimal(brut)
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    return format(dec, "f")


def _col_lettre(index_1: int) -> str:
    lettres = []
    n = index_1
    while n > 0:
        n, r = divmod(n - 1, 26)
        lettres.append(chr(65 + r))
    return "".join(reversed(lettres))


def exporter_csv(factures: list[dict[str, Any]]) -> bytes:
    """Genere un CSV UTF-8 avec BOM (separateur ';', compatible Excel Windows FR/AR)."""
    buf = io.StringIO()
    writer = csv.writer(
        buf, delimiter=";", quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n"
    )
    writer.writerow([lib for _, lib, _ in COLONNES_FACTURES])
    for f in factures:
        writer.writerow(
            ["" if f.get(k) is None else str(f.get(k)) for k, _, _ in COLONNES_FACTURES]
        )
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def _xml_feuille(entetes: list[str], lignes: list[list[tuple[Any, bool]]]) -> str:
    largeurs = [max(10, min(42, len(h) + 4)) for h in entetes]
    for row in lignes:
        for i, (val, _) in enumerate(row):
            if val is not None:
                largeurs[i] = max(largeurs[i], min(45, len(str(val)) + 3))

    cols_xml = "".join(
        f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
        for i, w in enumerate(largeurs, 1)
    )

    rows_xml: list[str] = []
    # Ligne 1 : en-tetes stylises (style 1)
    cells_head = []
    for c_idx, titre in enumerate(entetes, 1):
        ref = f"{_col_lettre(c_idx)}1"
        titre_xml = escape(_nettoyer_xml(titre))
        cells_head.append(
            f'<c r="{ref}" t="inlineStr" s="1"><is><t>{titre_xml}</t></is></c>'
        )
    rows_xml.append(f'<row r="1" ht="22" customHeight="1">{"".join(cells_head)}</row>')

    # Donnees
    for r_idx, row in enumerate(lignes, 2):
        cells = []
        for c_idx, (val, est_num) in enumerate(row, 1):
            ref = f"{_col_lettre(c_idx)}{r_idx}"
            if val is None or val == "":
                continue
            if est_num:
                num = _vers_nombre_excel(val)
                if num is not None:
                    style = "2" if "." in num else "0"
                    cells.append(f'<c r="{ref}" s="{style}"><v>{num}</v></c>')
                    continue
            txt = escape(_nettoyer_xml(val))
            cells.append(
                f'<c r="{ref}" t="inlineStr" s="0">'
                f'<is><t xml:space="preserve">{txt}</t></is></c>'
            )
        rows_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        "</sheetView></sheetViews>"
        f"<cols>{cols_xml}</cols>"
        f'<sheetData>{"".join(rows_xml)}</sheetData>'
        "</worksheet>"
    )


_STYLES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<numFmts count="1">'
    '<numFmt numFmtId="164" formatCode="#,##0.00"/>'
    "</numFmts>"
    '<fonts count="2">'
    '<font><sz val="10"/><name val="Calibri"/></font>'
    '<font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
    "</fonts>"
    '<fills count="3">'
    '<fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill>'
    '<fill><patternFill patternType="solid">'
    '<fgColor rgb="FF183344"/><bgColor indexed="64"/></patternFill></fill>'
    "</fills>"
    '<borders count="2">'
    "<border><left/><right/><top/><bottom/><diagonal/></border>"
    '<border><bottom style="thin"><color rgb="FFD0D7DE"/></bottom></border>'
    "</borders>"
    '<cellStyleXfs count="1">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>'
    "</cellStyleXfs>"
    '<cellXfs count="3">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0"/>'
    '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" '
    'applyFont="1" applyFill="1"/>'
    '<xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" '
    'applyNumberFormat="1"/>'
    "</cellXfs>"
    "</styleSheet>"
)


def exporter_xlsx(
    factures: list[dict[str, Any]],
    lignes: list[dict[str, Any]],
    calculs: dict[str, Any],
) -> bytes:
    """Genere un classeur Excel .xlsx multi-onglets (Factures, Articles, Synthese)."""
    rows_factures = [
        [(f.get(k), is_num) for k, _, is_num in COLONNES_FACTURES] for f in factures
    ]
    rows_lignes = [
        [(lig.get(k), is_num) for k, _, is_num in COLONNES_LIGNES] for lig in lignes
    ]
    entetes_synthese = [
        "Devise",
        "Nombre de factures",
        "Cumul Total HT",
        "Cumul TVA",
        "Cumul Total TTC",
        "Moyenne TTC",
        "Min TTC",
        "Max TTC",
    ]
    rows_synthese = []
    for devise, agg in (calculs.get("par_devise") or {}).items():
        rows_synthese.append(
            [
                (devise, False),
                (agg.get("nombre_factures"), True),
                (agg.get("total_ht"), True),
                (agg.get("montant_tva"), True),
                (agg.get("total_ttc"), True),
                (agg.get("moyenne_ttc"), True),
                (agg.get("min_ttc"), True),
                (agg.get("max_ttc"), True),
            ]
        )

    feuilles = [
        (
            "Factures",
            _xml_feuille([lib for _, lib, _ in COLONNES_FACTURES], rows_factures),
        ),
        ("Articles", _xml_feuille([lib for _, lib, _ in COLONNES_LIGNES], rows_lignes)),
        ("Synthese", _xml_feuille(entetes_synthese, rows_synthese)),
    ]

    ct_rel = "application/vnd.openxmlformats-package.relationships+xml"
    ct_wb = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
    ct_st = "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"
    ct_ws = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        f'<Default Extension="rels" ContentType="{ct_rel}"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/xl/workbook.xml" ContentType="{ct_wb}"/>'
        f'<Override PartName="/xl/styles.xml" ContentType="{ct_st}"/>'
        + "".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="{ct_ws}"/>'
            for i in range(1, len(feuilles) + 1)
        )
        + "</Types>"
    )

    rels_root = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        "<Relationships "
        'xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{ns_rel}/officeDocument" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'xmlns:r="{ns_rel}">'
        "<sheets>"
        + "".join(
            f'<sheet name="{escape(nom)}" sheetId="{i}" r:id="rId{i}"/>'
            for i, (nom, _) in enumerate(feuilles, 1)
        )
        + "</sheets></workbook>"
    )

    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        "<Relationships "
        'xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(
            f'<Relationship Id="rId{i}" Type="{ns_rel}/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(feuilles) + 1)
        )
        + f'<Relationship Id="rId{len(feuilles) + 1}" Type="{ns_rel}/styles" '
        'Target="styles.xml"/>' + "</Relationships>"
    )

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types.encode("utf-8"))
        zf.writestr("_rels/.rels", rels_root.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels.encode("utf-8"))
        zf.writestr("xl/styles.xml", _STYLES_XML.encode("utf-8"))
        for i, (_, xml_str) in enumerate(feuilles, 1):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", xml_str.encode("utf-8"))
    return out.getvalue()
