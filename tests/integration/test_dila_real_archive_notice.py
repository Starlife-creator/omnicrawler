"""Real-archive BOAMP 3.2.5 standard notice shape fixtures (offline synthetic IDs)."""
from __future__ import annotations

import json
from pathlib import Path
from xml.sax.saxutils import escape

from omnicrawler.extraction.dila_eforms import parse_dila_notice
from omnicrawler.services.tender_review import review_tenders

_ARCHIVE = "https://echanges.dila.gouv.fr/OPENDATA/BOAMP/FluxHistorique/Boamp_v240/"
_PROC = "42d4173f-d7b0-42e7-96e3-7b6677cc32c8"
_EMPTY_EXT = ('<x:UBLExtensions><x:UBLExtension><x:ExtensionContent><e:EformsExtension/>'
              '</x:ExtensionContent></x:UBLExtension></x:UBLExtensions>')
_ID1 = "e1aaf863-6854-4a78-8f2a-7444e765f791"
_ID2 = "fe4cf74a-ecdb-420e-a39e-dd96448dc332"


def _lot(key: str, title: str, day: str, internal: str | None, *, opening: str | None = None,
         question: str | None = None) -> str:
    inner = f'<b:ID schemeName="Lot">{key}</b:ID>'
    ident = f'<b:ID>{escape(internal)}</b:ID>' if internal is not None else ''
    optional = ''
    if question:
        optional += ('<a:AdditionalInformationRequestPeriod><b:EndDate>' + escape(question) +
                     '+01:00</b:EndDate><b:EndTime>10:00:00+01:00</b:EndTime></a:AdditionalInformationRequestPeriod>')
    if opening:
        optional += ('<a:OpenTenderEvent><b:OccurrenceDate>' + escape(opening) +
                     '+01:00</b:OccurrenceDate><b:OccurrenceTime>14:00:00+01:00</b:OccurrenceTime></a:OpenTenderEvent>')
    return (f'<a:ProcurementProjectLot>{inner}<a:ProcurementProject>{ident}<b:Name languageID="FRA">{escape(title)}</b:Name>'
            f'<b:Description languageID="FRA">{escape(title)} description</b:Description></a:ProcurementProject>'
            f'<a:TenderingProcess><a:TenderSubmissionDeadlinePeriod><b:EndDate>{escape(day)}+01:00</b:EndDate>'
            f'<b:EndTime>12:00:00+01:00</b:EndTime></a:TenderSubmissionDeadlinePeriod>{optional}'
            '</a:TenderingProcess></a:ProcurementProjectLot>')


def _changes(parent: str | None, *, change_blocks: list[tuple[str, str, str]] | None = None,
             reason: list[tuple[str, str]] | None = None) -> str:
    if not parent:
        return ''
    blocks = ['<d:ChangedNoticeIdentifier>' + escape(parent) + '</d:ChangedNoticeIdentifier>']
    for description, section, doc_indicator in change_blocks or []:
        blocks.append('<c:Change><d:ChangeDescription languageID="FRA">' + escape(description) +
                      '</d:ChangeDescription><d:ProcurementDocumentsChangeIndicator>' + doc_indicator +
                      '</d:ProcurementDocumentsChangeIndicator><c:ChangedSection><d:ChangedSectionIdentifier>' +
                      escape(section) + '</d:ChangedSectionIdentifier></c:ChangedSection></c:Change>')
    for code, text in reason or []:
        blocks.append('<c:ChangeReason><b:ReasonCode listName="change-corrig-justification">' + escape(code) +
                      '</b:ReasonCode><d:ReasonDescription languageID="FRA">' + escape(text) +
                      '</d:ReasonDescription></c:ChangeReason>')
    return ('<x:UBLExtensions><x:UBLExtension><x:ExtensionContent><e:EformsExtension><c:Changes>' + ''.join(blocks) +
            '</c:Changes></e:EformsExtension></x:ExtensionContent></x:UBLExtension></x:UBLExtensions>')


def _xml(notice_id: str, version: str, web: str, published: str, lots: list[str], *,
         parent: str | None = None, parent_web: str | None = None, parent_webs: list[str] | None = None,
         changes: str = '', sdk: str = 'eforms-sdk-1.13') -> str:
    webs = parent_webs if parent_webs is not None else ([parent_web] if parent_web else [])
    previous = ''.join(f'<ANNONCE_ANTERIEUR><IDWEB>{w}</IDWEB></ANNONCE_ANTERIEUR>' for w in webs)
    return ('<o:ann xmlns:o="http://boamp.journal-officiel.gouv.fr/XML/3.2.5" ' +
            'xmlns:b="urn:boamp:names:specification:ubl:schema:xsd:CommonBasicComponents-2" ' +
            'xmlns:a="urn:boamp:names:specification:ubl:schema:xsd:CommonAggregateComponents-2" ' +
            'xmlns:x="urn:boamp:names:specification:ubl:schema:xsd:CommonExtensionComponents-2" ' +
            'xmlns:e="http://data.europa.eu/p27/eforms-ubl-extensions/1" ' +
            'xmlns:c="http://data.europa.eu/p27/eforms-ubl-extension-aggregate-components/1" ' +
            'xmlns:d="http://data.europa.eu/p27/eforms-ubl-extension-basic-components/1">' +
            '<DONNEES><EFORMS><ContractNotice>' + (changes or _EMPTY_EXT) +
            f'<b:UBLVersionID>2.3</b:UBLVersionID><b:CustomizationID>{sdk}</b:CustomizationID>' +
            f'<b:ID schemeName="notice-id">{notice_id}</b:ID><b:ContractFolderID>{_PROC}</b:ContractFolderID>' +
            f'<b:VersionID>{version}</b:VersionID><b:NoticeLanguageCode>FRA</b:NoticeLanguageCode>' +
            ''.join(lots) + '</ContractNotice></EFORMS></DONNEES>' +
            f'<GESTION><REFERENCE><IDWEB>{web}</IDWEB>{previous}</REFERENCE>' +
            f'<INDEXATION><SCHEMA>3.2.5</SCHEMA><DATE_PUBLICATION>{published}</DATE_PUBLICATION></INDEXATION></GESTION></o:ann>')


def _write_job(tmp: Path, entries: list[tuple[str, str, str]]) -> Path:
    notices = []
    for name, published, xml in entries:
        (tmp / name).write_text(xml, encoding='utf-8')
        web = xml.split('<IDWEB>', 1)[1].split('</IDWEB>', 1)[0]
        notices.append({'file': name, 'source': _ARCHIVE + published.replace('-', '/') + '/' + web + '.xml'})
    job = tmp / 'job.json'
    job.write_text(json.dumps({'notices': notices, 'rule': {'selector': 'time.reception-des-offres'}}), encoding='utf-8')
    return job


def test_real_archive_shape_identifier_only_correction(tmp_path):
    original = _xml(_ID1, '01', '25-000001', '2025-01-01', [_lot('LOT-0001', 'Nettoyage des locaux', '2025-01-10', '2025267ESP')])
    parent = _ID1 + '-01'
    corrected = _xml(_ID2, '02', '25-000002', '2025-01-02',
                     [_lot('LOT-0001', 'Nettoyage des locaux', '2025-01-15', '2025267ESP')],
                     parent=parent, parent_web='25-000001', changes=_changes(parent))
    report = review_tenders(_write_job(tmp_path, [('a.xml', '2025-01-01', original), ('b.xml', '2025-01-02', corrected)]))
    assert report['status'] == 'ready_for_review' and report['issues'] == []
    assert report['affected_lots'] == ['LOT-0001'] and len(report['changes']) == 1
    assert report['changes'][0]['before']['value'] == '2025-01-10T12:00:00'
    assert report['changes'][0]['after']['value'] == '2025-01-15T12:00:00'
    assert [len(n['claims']) for n in report['notices']] == [0, 0]


def test_real_archive_shape_multi_lot_procedure_claims(tmp_path):
    titles = ['Mobiliers de bureau', 'Tables et chaises']
    original = _xml(_ID1, '01', '25-000010', '2025-11-20', [
        _lot('LOT-0001', titles[0], '2025-12-18', '1', opening='2025-12-18', question='2025-12-10'),
        _lot('LOT-0002', titles[1], '2025-12-18', None, opening='2025-12-18'),
    ])
    changes = _changes(_ID1 + '-01', change_blocks=[
        ('Remise des offres: Au lieu du 18/12/2025 à 12h00 au plus tard. Lire 05/01/2026 à 12h00 au plus tard.', 'PROCEDURE', 'true'),
        ("Date d'ouverture des offres: Au lieu du 18/12/2025 à 14h00 au plus tard. Lire 05/01/2026 à 14h00 au plus tard.", 'PROCEDURE', 'true'),
    ], reason=[('update-add', 'Remise des offres: Au lieu du 18/12/2025 à 12h00 au plus tard. Lire 05/01/2026 à 12h00 au plus tard.')])
    corrected = _xml(_ID2, '01', '25-000011', '2025-12-03', [
        _lot('LOT-0001', titles[0], '2026-01-05', '1', opening='2026-01-05', question='2025-12-10'),
        _lot('LOT-0002', titles[1], '2026-01-05', None, opening='2026-01-05'),
    ], parent=_ID1 + '-01', parent_web='25-000010', changes=changes)
    report = review_tenders(_write_job(tmp_path, [('a.xml', '2025-11-20', original), ('b.xml', '2025-12-03', corrected)]))
    assert report['status'] == 'ready_for_review' and report['issues'] == []
    assert report['affected_lots'] == ['LOT-0001', 'LOT-0002'] and len(report['changes']) == 2
    assert [len(n['claims']) for n in report['notices']] == [0, 2]
    assert report['notices'][1]['claims'][0]['declared_lots'] == ['LOT-0001', 'LOT-0002']
    assert report['notices'][1]['claims'][1]['non_lot_scope'] is True


def test_real_archive_shape_title_change_is_rejected(tmp_path):
    original = _xml(_ID1, '01', '25-000020', '2025-01-01', [_lot('LOT-0001', 'Ancien titre', '2025-01-10', '1')])
    parent = _ID1 + '-01'
    corrected = _xml(_ID2, '02', '25-000021', '2025-01-02', [_lot('LOT-0001', 'Nouveau titre', '2025-01-15', '1')],
                     parent=parent, parent_web='25-000020', changes=_changes(parent))
    report = review_tenders(_write_job(tmp_path, [('a.xml', '2025-01-01', original), ('b.xml', '2025-01-02', corrected)]))
    assert report['status'] == 'needs_review'
    assert {'reason': 'dila_identity_mismatch', 'notice_index': 1} in report['issues']


def test_real_archive_shape_requires_matching_archive_url():
    original = _xml(_ID1, '01', '25-000030', '2025-01-01', [_lot('LOT-0001', 'Titre', '2025-01-10', '1')])
    try:
        parse_dila_notice(original.encode(), 'time.reception-des-offres', _ARCHIVE + '2025/01/02/25-000030.xml')
    except ValueError:
        pass
    else:
        raise AssertionError('mismatched archive URL accepted')


def test_real_archive_shape_multi_previous_cumulative_correction(tmp_path):
    original = _xml(_ID1, '01', '25-000040', '2025-01-01', [_lot('LOT-0001', 'Nettoyage', '2025-01-10', '1')])
    parent = _ID1 + '-01'
    corrected = _xml(_ID2, '02', '25-000043', '2025-01-03', [_lot('LOT-0001', 'Nettoyage', '2025-01-15', '1')],
                     parent=parent, parent_webs=['25-000040', '25-000041', '25-000042'],
                     changes=_changes(parent))
    report = review_tenders(_write_job(tmp_path, [('a.xml', '2025-01-01', original), ('b.xml', '2025-01-03', corrected)]))
    assert report['status'] == 'ready_for_review' and report['issues'] == []
    assert report['affected_lots'] == ['LOT-0001']
    assert report['notices'][1]['wrapper_history'] == ['25-000040', '25-000041', '25-000042']


def test_real_archive_shape_intermediate_version_cannot_skip_parent_revision(tmp_path):
    intermediate = _xml('33333333-3333-4333-8333-333333333333', '01', '25-000051', '2025-01-02',
                        [_lot('LOT-0001', 'Nettoyage', '2025-01-12', '1')],
                        parent=_ID1 + '-01', parent_web='25-000050', changes=_changes(_ID1 + '-01'))
    corrected = _xml(_ID2, '02', '25-000052', '2025-01-03', [_lot('LOT-0001', 'Nettoyage', '2025-01-15', '1')],
                     parent=_ID1 + '-01', parent_webs=['25-000050', '25-000051'],
                     changes=_changes(_ID1 + '-01'))
    report = review_tenders(_write_job(tmp_path, [('a.xml', '2025-01-02', intermediate), ('b.xml', '2025-01-03', corrected)]))
    assert report['status'] == 'needs_review'
    assert {'reason': 'predecessor_mismatch', 'notice_index': 1} in [
        {k: v for k, v in row.items() if k in {'reason', 'notice_index'}} for row in report['issues']]


def test_real_archive_shape_ted_parent_uses_wrapper_history(tmp_path):
    original = _xml(_ID1, '01', '25-000060', '2025-01-01', [_lot('LOT-0001', 'Nettoyage', '2025-01-10', '1')])
    corrected = _xml(_ID2, '02', '25-000063', '2025-01-03', [_lot('LOT-0001', 'Nettoyage', '2025-01-15', '1')],
                     parent_webs=['25-000060', '25-000061', '25-000062'], changes=_changes('741825-2025'))
    report = review_tenders(_write_job(tmp_path, [('a.xml', '2025-01-01', original), ('b.xml', '2025-01-03', corrected)]))
    assert report['status'] == 'ready_for_review' and report['issues'] == []
    assert report['affected_lots'] == ['LOT-0001']
    assert report['notices'][1]['parent'] == '741825-2025'
    assert report['notices'][1]['wrapper_history'] == ['25-000060', '25-000061', '25-000062']
