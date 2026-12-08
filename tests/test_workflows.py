"""Offline regression tests. All data is synthetic; HTTP is mocked."""

import json
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
import requests
from openpyxl import load_workbook
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (ArrayObject, DictionaryObject, FloatObject, NameObject,
                           TextStringObject)

from app import main as gui
from core import pdf_extractor, pdf_filler, team_builder
from src.file_utils import copy_rename, filesorter
from src.quercus_api import TIMEOUT, get_pages, request
from src.quercus_assignment import QuercusAssignment
from src.quercus_course import QuercusCourse, UploadPlan
from src.safety import atomic_write, check_outputs, matches_identifier, safe_component


def response(data, links=None):
    result = Mock()
    result.json.return_value = data
    result.links = links or {}
    return result


def form_pdf(path):
    """Create a real two-page AcroForm without external PDF-generation packages."""
    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({
        NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'),
        NameObject('/BaseFont'): NameObject('/Helvetica'),
    }))
    fields = ArrayObject()
    for name in ('Name', 'Feedback'):
        page = writer.add_blank_page(width=300, height=300)
        widget = DictionaryObject({
            NameObject('/Type'): NameObject('/Annot'), NameObject('/Subtype'): NameObject('/Widget'),
            NameObject('/FT'): NameObject('/Tx'), NameObject('/T'): TextStringObject(name),
            NameObject('/V'): TextStringObject('original'),
            NameObject('/DA'): TextStringObject('/Helv 10 Tf 0 g'),
            NameObject('/Rect'): ArrayObject([FloatObject(x) for x in (10, 10, 200, 30)]),
        })
        ref = writer._add_object(widget)
        fields.append(ref)
        page[NameObject('/Annots')] = ArrayObject([ref])
    writer._root_object[NameObject('/AcroForm')] = writer._add_object(DictionaryObject({
        NameObject('/Fields'): fields,
        NameObject('/DR'): DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/Helv'): font})}),
        NameObject('/DA'): TextStringObject('/Helv 10 Tf 0 g'),
    }))
    writer.write(str(path))


class TempTest(unittest.TestCase):
    def setUp(self):
        preferred = Path(os.environ.get('LOCALAPPDATA', '')) / 'Temp' / 'opencode'
        self.temp = tempfile.TemporaryDirectory(dir=preferred if preferred.is_dir() else None)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.logs = []

    def csv(self, data, name='students.csv'):
        path = self.root / name
        pd.DataFrame(data).to_csv(path, index=False)
        return path


class SafetyTests(TempTest):
    def test_literal_delimited_matching(self):
        for name in ['12.pdf', '12_rubric.pdf', 'report-12.pdf', '12.feedback.PDF']:
            self.assertTrue(matches_identifier(name, '12'))
        for name in ['123.pdf', 'a12.pdf', '12a.pdf']:
            self.assertFalse(matches_identifier(name, '12'))
        self.assertFalse(matches_identifier('report-12.pdf', '12', prefix=True))
        self.assertTrue(matches_identifier('a+b_rubric.pdf', 'a+b', prefix=True))

    def test_unsafe_components(self):
        for value in ['', '../student', '..', 'C:\\file', 'a/b', 'NUL', 'CON.txt', 'a?b']:
            with self.subTest(value=value), self.assertRaises(ValueError):
                safe_component(value)

    def test_preflight_rejects_duplicate_and_input_outputs(self):
        with self.assertRaises(ValueError):
            check_outputs([self.root/'A.pdf', self.root/'a.pdf'])
        with self.assertRaises(ValueError):
            check_outputs([self.root/'a.pdf'], overwrite=True, inputs=[self.root/'a.pdf'])

    def test_overwrite_requires_explicit_approval(self):
        path = self.root/'exists.txt'
        path.write_text('old')
        with self.assertRaises(FileExistsError):
            check_outputs([path])
        with self.assertRaises(FileExistsError):
            check_outputs([path], confirm_overwrite=lambda paths: False)
        check_outputs([path], confirm_overwrite=lambda paths: True)
        self.assertEqual(path.read_text(), 'old')

    def test_invalid_output_parents_fail_preflight(self):
        path = self.root/'file'; path.write_text('not a directory')
        with self.assertRaises(ValueError):
            check_outputs([self.root/'valid.txt', path/'nested.txt'])
        with self.assertRaises(ValueError):
            check_outputs([self.root/'directory', self.root/'directory'/'nested.txt'])

    def test_atomic_failure_preserves_existing_output(self):
        path = self.root/'exists.txt'
        path.write_text('old')
        def fail(temp):
            temp.write_text('partial')
            raise RuntimeError('failed')
        with self.assertRaises(RuntimeError):
            atomic_write(path, fail)
        self.assertEqual(path.read_text(), 'old')
        self.assertEqual(list(self.root.iterdir()), [path])


class FileTests(TempTest):
    def setUp(self):
        super().setUp()
        self.source = self.root/'rubric.pdf'
        self.source.write_bytes(b'template')

    def test_named_and_numeric_columns_and_nested_output(self):
        students = self.csv({'id': ['001', '002'], 'Name': ['First Student', 'Second']})
        targets = copy_rename(students, self.source, self.root/'nested'/'out', ['id', 1], log=self.logs.append)
        self.assertEqual(targets[0].name, '001_first_student_rubric.pdf')
        self.assertEqual(targets[0].read_bytes(), b'template')

    def test_duplicate_outputs_fail_before_any_copy(self):
        students = self.csv({'id': ['same', 'same']})
        with self.assertRaises(ValueError):
            copy_rename(students, self.source, self.root/'out')
        self.assertFalse((self.root/'out').exists())

    def test_overwrite_denied_preserves_batch(self):
        students = self.csv({'id': ['001', '002']})
        targets = copy_rename(students, self.source, self.root/'out', log=self.logs.append)
        targets[0].write_bytes(b'existing')
        with self.assertRaises(FileExistsError):
            copy_rename(students, self.source, self.root/'out')
        self.assertEqual(targets[0].read_bytes(), b'existing')
        copy_rename(students, self.source, self.root/'out', confirm_overwrite=lambda p: True, log=self.logs.append)
        self.assertEqual(targets[0].read_bytes(), b'template')

    def test_sort_exact_ids_missing_report_and_move(self):
        students = self.csv({'id': ['12', '123', '999'], 'section': ['A', 'A', 'B']})
        folder = self.root/'incoming'; folder.mkdir()
        (folder/'123_rubric.pdf').write_bytes(b'123')
        (folder/'12_rubric.pdf').write_bytes(b'12')
        missing = filesorter(students, folder, ['section', 'id'], self.root/'out', True, 'id', log=self.logs.append)
        self.assertEqual(missing, ['999'])
        self.assertEqual((self.root/'out'/'A'/'12'/'12_rubric.pdf').read_bytes(), b'12')
        self.assertEqual(list(folder.iterdir()), [])

    def test_ambiguous_sort_does_not_move_any_files(self):
        students = self.csv({'id': ['12', '123']})
        folder = self.root/'incoming'; folder.mkdir()
        path = folder/'12_123.pdf'; path.write_bytes(b'keep')
        with self.assertRaises(ValueError):
            filesorter(students, folder, [], self.root/'out', True)
        self.assertTrue(path.exists())
        self.assertFalse((self.root/'out').exists())

    def test_blank_id_and_invalid_columns_rejected(self):
        students = self.csv({'id': ['']})
        with self.assertRaises(ValueError):
            copy_rename(students, self.source, self.root/'out')
        with self.assertRaises(ValueError):
            copy_rename(students, self.source, self.root/'out', ['missing'])


class PdfTests(TempTest):
    def setUp(self):
        super().setUp()
        self.template = self.root/'template.pdf'
        form_pdf(self.template)
        self.excel = self.root/'students.xlsx'

    def test_fill_and_extract_all_pages(self):
        pd.DataFrame({'ID': ['001', '002'], 'Name': ['First', 'Second'], 'Feedback': ['Good', 'Great']}).to_excel(self.excel, index=False)
        targets = pdf_filler.run(str(self.template), str(self.excel), str(self.root/'out'), log=self.logs.append)
        self.assertEqual(targets[0].name, '001.pdf')
        for target, name, feedback in zip(targets, ['First', 'Second'], ['Good', 'Great']):
            reader = PdfReader(target)
            self.assertEqual(len(reader.pages), 2)
            self.assertEqual(reader.get_fields()['Name']['/V'], name)
            self.assertEqual(reader.get_fields()['Feedback']['/V'], feedback)
        self.assertEqual(PdfReader(self.template).get_fields()['Name']['/V'], 'original')

    def test_blank_field_list_extracts_all_and_union_preserves_alias(self):
        rows = pdf_extractor.build_output_rows([str(self.template)], [], log=self.logs.append)
        self.assertEqual(rows[0]['Name'], 'original')
        rows = pdf_extractor.build_output_rows([str(self.template)], [{'pdf_name':'Name', 'column_name':'Student'}], True, log=self.logs.append)
        self.assertEqual(rows[0]['Student'], 'original')
        self.assertIn('Feedback', rows[0])

    def test_pdf_export_preserves_literal_text(self):
        output = self.root / 'export.xlsx'
        rows = [{'=Heading': '=1+1', 'Feedback': '#N/A'}]
        pdf_extractor.write_workbook(output, rows)
        with output.open('rb') as stream:
            workbook = load_workbook(stream)
            for address, expected in {'A1': '=Heading', 'A2': '=1+1', 'B2': '#N/A'}.items():
                cell = workbook.active[address]
                self.assertEqual((cell.value, cell.data_type), (expected, 's'))

    def test_nonfillable_and_corrupt_pdf_fail_explicitly(self):
        writer = PdfWriter(); writer.add_blank_page(width=100, height=100)
        plain = self.root/'plain.pdf'; writer.write(str(plain))
        pd.DataFrame({'ID':['1'], 'Name':['Test']}).to_excel(self.excel, index=False)
        with self.assertRaises(ValueError):
            pdf_filler.run(str(plain), str(self.excel), str(self.root/'out'))
        with self.assertRaises(ValueError):
            pdf_extractor.get_pdf_form_data(str(plain))
        bad = self.root/'broken.pdf'; bad.write_bytes(b'not a pdf')
        with self.assertLogs('pypdf',level='WARNING'), self.assertRaises(Exception):
            pdf_extractor.get_pdf_form_data(str(bad))

    def test_duplicate_and_unsafe_pdf_names_fail_before_writes(self):
        for ids in [['a', 'A'], ['ok', '../bad'], ['ok', '']]:
            pd.DataFrame({'ID': ids, 'Name': ['One', 'Two']}).to_excel(self.excel, index=False)
            with self.assertRaises(ValueError):
                pdf_filler.run(str(self.template), str(self.excel), str(self.root/'out'))
            self.assertFalse((self.root/'out').exists())

    def test_pdf_overwrite_confirmation(self):
        pd.DataFrame({'ID':['1'], 'Name':['First']}).to_excel(self.excel, index=False)
        args = (str(self.template), str(self.excel), str(self.root/'out'))
        pdf_filler.run(*args, log=self.logs.append)
        with self.assertRaises(FileExistsError):
            pdf_filler.run(*args)
        pdf_filler.run(*args, log=self.logs.append, confirm_overwrite=lambda paths: True)


class ApiTests(TempTest):
    def test_checked_request_has_timeout_and_no_retries(self):
        with patch('src.quercus_api.requests.request', return_value=response({})) as http:
            result = request('PUT', 'https://example.test', data={'grade':1})
            self.assertEqual(http.call_args.kwargs['timeout'], TIMEOUT)
            result.raise_for_status.assert_called_once()
        with patch('src.quercus_api.requests.request', side_effect=requests.Timeout) as http:
            with self.assertRaises(requests.Timeout):
                request('PUT', 'https://example.test')
            http.assert_called_once()

    def test_pagination_uses_next_relation_and_handles_no_link(self):
        pages = [response([{'id':1}], {'last':{'url':'https://example.test/last'}, 'next':{'url':'?page=2'}}), response([{'id':2}])]
        with patch('src.quercus_api.request', side_effect=pages) as http:
            self.assertEqual(len(get_pages('https://example.test/students', {})), 2)
            self.assertEqual(http.call_args.args[1], 'https://example.test/students?page=2')

    def test_bad_pagination_and_http_errors_rejected(self):
        for next_url in ['https://evil.test/students', 'https://example.test/students']:
            with patch('src.quercus_api.request', return_value=response([], {'next':{'url':next_url}})):
                with self.assertRaises(ValueError):
                    get_pages('https://example.test/students', {})
        rejected = response({'error':'bad token'})
        rejected.raise_for_status.side_effect = requests.HTTPError('401')
        with patch('src.quercus_api.requests.request', return_value=rejected):
            with self.assertRaises(requests.HTTPError):
                request('GET', 'https://example.test')

    def assignment(self):
        assignment = object.__new__(QuercusAssignment)
        assignment.course_id = '1'; assignment.assignment_id = '2'
        assignment.assignment = {'name':'Test', 'group_category_id':None}
        assignment.auth_key = {'Authorization':'Bearer secret'}
        assignment.endpoints = {'submission':'https://q.utoronto.ca/api/v1/courses/1/assignments/2/submissions/sis_user_id:'}
        return assignment

    def test_all_upload_folders_and_exact_prefix(self):
        assignment = self.assignment()
        folders = [self.root/'first', self.root/'second']
        for folder in folders:
            folder.mkdir(); (folder/'12_rubric.PDF').write_bytes(b'pdf'); (folder/'123.pdf').write_bytes(b'other')
        with patch.object(assignment, 'upload_file') as upload:
            count, _, paths = assignment.upload('12', folders)
            self.assertEqual(count, 2)
            self.assertEqual(upload.call_count, 2)
            self.assertTrue(all(p.name == '12_rubric.PDF' for p in paths))
        (folders[1]/'12_other.pdf').write_bytes(b'ambiguous')
        with patch.object(assignment, 'upload_file') as upload:
            with self.assertRaises(ValueError):
                assignment.upload('12', folders)
            upload.assert_not_called()

    def test_missing_upload_pdf_fails_before_remote_write(self):
        assignment = self.assignment()
        with patch.object(assignment, 'upload_file') as upload:
            with self.assertRaises(ValueError):
                assignment.upload('12', [self.root])
            upload.assert_not_called()

    def test_upload_checks_all_stages_closes_file_and_omits_token_for_storage(self):
        assignment = self.assignment()
        pdf = self.root/'12.pdf'; pdf.write_bytes(b'pdf')
        calls = []
        def http(method, url, **kwargs):
            calls.append((method, url, kwargs))
            if url.endswith('/comments/files'):
                self.assertEqual(kwargs['data']['content_type'], 'application/pdf')
                return response({'upload_url':'https://storage.test/upload', 'upload_params':{'key':'value'}})
            if method == 'POST':
                self.assertNotIn('headers', kwargs)
                self.assertFalse(kwargs['files']['file'][1].closed)
                return response({'id':42})
            return response({})
        with patch('src.quercus_assignment.request', side_effect=http):
            assignment.upload_file('12', pdf)
        self.assertEqual(len(calls), 3)
        self.assertTrue(calls[1][2]['files']['file'][1].closed)
        self.assertEqual(calls[2][2]['data']['comment[file_ids][]'], [42])

    def test_attachment_failure_is_not_reported_as_success(self):
        assignment = self.assignment()
        pdf = self.root/'12.pdf'; pdf.write_bytes(b'pdf')
        upload_response = response({'upload_url':'https://storage.test/upload', 'upload_params':{}})
        with patch('src.quercus_assignment.request', side_effect=[upload_response, response({'id':42}), requests.HTTPError('403')]):
            plan = UploadPlan(assignment, 'Test', [{'id':'12','grade':None,'files':[pdf]}], True)
            results = QuercusCourse.execute_upload(plan, confirmed=True, log=self.logs.append)
        self.assertEqual(results[0]['files_uploaded'], 0)
        self.assertIn('403', results[0]['error'])

    def test_group_list_and_members_use_pagination(self):
        assignment = self.assignment()
        assignment.assignment['group_category_id'] = 5
        with patch('src.quercus_assignment.get_pages', return_value=[{'name':'Team 1','id':8}]) as pages:
            assignment.group_ids = assignment._get_groups()
            self.assertIn('/group_categories/5/groups', pages.call_args.args[0])
        with patch('src.quercus_assignment.get_pages', return_value=[{'sis_user_id':'001'}, {'sis_user_id':'002'}]):
            members = assignment.group_data_parser({'id':'Team 1', 'grade':80})
            self.assertEqual([s['id'] for s in members], ['001','002'])

    def course(self):
        course = object.__new__(QuercusCourse)
        course.course_id = '1'; course.token = 'secret'; course.course_info = {'name':'Test Course'}
        course.students = [{'sis_user_id':'001'}, {'sis_user_id':'002'}]
        return course

    def test_upload_preview_cancel_and_files_only_without_grade_column(self):
        course = self.course(); assignment = Mock()
        assignment.is_group.return_value = False
        assignment.find_files.return_value = [self.root/'001.pdf']
        csv = self.csv({'id':['001']})
        with patch('src.quercus_course.QuercusAssignment', return_value=assignment):
            result = course.upload_grades('2', csv, True, [self.root], confirm=lambda summary: False, log=self.logs.append)
            self.assertEqual(result, [])
            assignment.post_grade.assert_not_called(); assignment.upload_file.assert_not_called()
            plan = course.prepare_upload('2', csv, True, [self.root])
            self.assertEqual(plan.students[0]['id'], '001')

    def test_bad_grades_unknown_and_duplicate_ids_rejected(self):
        course = self.course(); assignment = Mock()
        assignment.is_group.return_value = False
        assignment.find_files.return_value = []
        with patch('src.quercus_course.QuercusAssignment', return_value=assignment):
            for data in [{'id':['001'], 'grade':['NaN']}, {'id':['001'], 'grade':['inf']},
                         {'id':['001'], 'grade':['-1']}, {'id':['unknown'], 'grade':['10']},
                         {'id':['001','001'], 'grade':['10','20']}]:
                with self.subTest(data=data), self.assertRaises(ValueError):
                    course.prepare_upload('2', self.csv(data), False)
        assignment.post_grade.assert_not_called()

    def test_execution_confirmation_and_partial_failure_report(self):
        assignment = Mock()
        assignment.post_grade.side_effect = [requests.Timeout('uncertain'), None]
        plan = UploadPlan(assignment, 'Test', [{'id':'001','grade':80,'files':[Path('one.pdf')]},
                                              {'id':'002','grade':90,'files':[]}], False)
        with self.assertRaises(ValueError):
            QuercusCourse.execute_upload(plan)
        results = QuercusCourse.execute_upload(plan, confirmed=True, log=self.logs.append)
        self.assertEqual(results[0]['grade'], 'unconfirmed')
        self.assertTrue(results[0]['error'])
        self.assertEqual(results[1]['grade'], 'posted')
        assignment.upload_file.assert_not_called()
        self.assertIn('1 failed', self.logs[-1])

    def test_roster_export_handles_optional_fields_and_single_name(self):
        course = self.course()
        course.students = [{'id':1,'sis_user_id':'001','sortable_name':'Cher'},
                           {'id':2,'sis_user_id':'002','sortable_name':'Last, First'}]
        df = course.generate_student_dataframe(log=self.logs.append)
        self.assertEqual(len(df), 2)
        self.assertEqual(df.iloc[0]['lname'], 'Cher')
        self.assertEqual(df.iloc[1]['fname'], 'First')


class TeamTests(TempTest):
    def config(self):
        return {'input_excel':str(self.root/'students.xlsx'), 'output_excel':str(self.root/'out'/'teams.xlsx'),
                'id_col':'id', 'block_cols':['Block'], 'constraints':{'team_sizes_allowed':[4,5]},
                'objectives':{}, 'solver_num_workers':1, 'solver_max_time_seconds':5}

    def test_sizes_include_intermediate_and_preserve_four_five_policy(self):
        self.assertEqual(team_builder.compute_team_capacities(7,[3,4,5]).capacities, [4,3])
        self.assertEqual(team_builder.compute_team_capacities(20,[4,5]).capacities, [4]*5)
        self.assertEqual(team_builder.compute_team_capacities(8,[4]).capacities, [4,4])
        for sizes in [[],[0,4],[-1,5],[4.5]]:
            with self.assertRaises(ValueError):
                team_builder.compute_team_capacities(8,sizes)

    def test_full_pipeline_one_row_per_team_and_block(self):
        cfg = self.config()
        cfg['constraints']['band_pairing_rule'] = {'enabled':True, 'low_values':[0,1], 'required_value_for_others':3}
        pd.DataFrame({'id':['001','002','003','004'], 'Block':['A']*4, 'BAND':[1,3,3,3]}).to_excel(cfg['input_excel'], index=False)
        team_builder.run(cfg, log=self.logs.append)
        sheets = pd.read_excel(cfg['output_excel'], sheet_name=None)
        self.assertEqual(set(sheets), {'Assignments','Summary','TeamStats','BlockStats','Flags'})
        stats = sheets['TeamStats']
        self.assertEqual(len(stats),1); self.assertEqual(len(sheets['BlockStats']),1)
        self.assertEqual(stats.iloc[0]['band_3'],3)
        self.assertEqual(stats.iloc[0]['band_1'],1)
        self.assertTrue(stats.iloc[0]['check_all_ok'])
        self.assertNotIn('level_2',stats.columns)
        with self.assertRaises(FileExistsError):
            team_builder.run(cfg, log=self.logs.append)

    def test_disabled_rules_and_custom_band_values_in_stats(self):
        cfg = self.config(); cfg['constraints']['band_pairing_rule'] = {'enabled':True,'low_values':[2],'required_value_for_others':4}
        df = pd.DataFrame({'id':['a','b','c','d'],'Block':['A']*4,'team_label':['A-T01']*4,
                           'Gender':['F','M','M','M'],'On Campus':[False,True,True,True],'BAND':[2,4,4,4]})
        path = self.root/'stats.xlsx'
        with pd.ExcelWriter(path,engine='openpyxl') as writer:
            team_builder.add_statistics_sheets(df,cfg,writer)
        stats = pd.read_excel(path,sheet_name='TeamStats')
        self.assertTrue(stats.iloc[0]['check_all_ok'])
        self.assertEqual(stats.iloc[0]['band_low_count'],1)

    def test_enabled_missing_columns_fail_explicitly(self):
        cfg = self.config(); cfg['constraints']['gender_constraint'] = {'enabled':True,'rule':'not_exactly_one_female'}
        with self.assertRaisesRegex(ValueError,'Gender'):
            team_builder.validate_input(pd.DataFrame({'id':['a']}),cfg)

    def test_duplicate_ids_and_blank_blocks_rejected(self):
        cfg = self.config()
        for data in [{'id':['a','a','c','d'],'Block':['A']*4}, {'id':['a','b','c','d'],'Block':['A','A',None,'A']}]:
            pd.DataFrame(data).to_excel(cfg['input_excel'],index=False)
            with self.assertRaises(ValueError):
                team_builder.run(cfg,log=self.logs.append)
        self.assertFalse(Path(cfg['output_excel']).exists())

    def test_missing_exceptions_file_not_silently_ignored(self):
        with self.assertRaises(ValueError):
            team_builder.load_exceptions({'exceptions':{'enabled':True,'csv_path':str(self.root/'missing.csv')}})

    def test_all_rules_and_objectives_with_real_solver(self):
        cfg = self.config()
        cfg['constraints'].update({
            'no_repeat_teammates':{'enabled':True,'prev_team_col':'Previous'},
            'gender_constraint':{'enabled':True,'gender_col':'Gender','rule':'not_exactly_one_female','female_values':['F']},
            'commute_support_for_long_commuters':{'enabled':True},
            'no_single_off_campus_member':{'enabled':True,'on_campus_col':'Lives on Campus'},
            'band_pairing_rule':{'enabled':True},
        })
        cfg['objectives'] = {
            'on_campus_residence_match':{'enabled':True,'on_campus_col':'Lives on Campus'},
            'off_campus_commute_match':{'enabled':True,'on_campus_col':'Lives on Campus'},
            'band1_mandarin_comfortable_pair':{'enabled':True},
            'p1_grade_spread':{'enabled':True},
            'categorical_spread':[{'col':'Category','weight':1}],
            'binary_balance':[{'col':'Lives on Campus','weight':1}],
        }
        ids = [f'{i:03}' for i in range(1,9)]
        df = pd.DataFrame({'id':ids,'Block':['A']*8,'Previous':['1','2','3','4']*2,
                           'Gender':['F','F']+['M']*6,'Commute':['60-90min','30-60min']+['0-30min']*6,
                           'Lives on Campus':[False]*4+[True]*4,'BAND':[1]+[3]*7,
                           'Residence':['']*4+['R1','R1','R2','R2'],
                           'Mandarin':['comfortable']*2+['basic']*6,'P1 Grade':[55,65,75,85,95,60,70,80],
                           'Category':['X','Y']*4})
        df.to_excel(cfg['input_excel'], index=False)
        exceptions = self.csv({'type':['force_team','prefer_pair','cannot_pair'],
                               'student_a':['001','001','001'],'student_b':['','002','003'],
                               'team_label':['A-T01','',''],'weight':['','2','']}, 'exceptions.csv')
        cfg['exceptions'] = {'enabled':True,'csv_path':str(exceptions)}
        team_builder.run(cfg, log=self.logs.append)
        sheets = pd.read_excel(cfg['output_excel'], sheet_name=None)
        self.assertEqual(len(sheets['TeamStats']),2)
        self.assertTrue(sheets['TeamStats']['check_all_ok'].all())
        self.assertEqual(sheets['TeamStats']['band_1'].sum(),1)
        self.assertEqual(sheets['TeamStats']['off_campus_count'].sum(),4)
        assigned = pd.read_excel(cfg['output_excel'],sheet_name='Assignments',dtype={'id':str}).set_index('id')
        self.assertEqual(assigned.loc['001','team_label'], 'A-T01')
        self.assertEqual(assigned.loc['001','team_label'], assigned.loc['002','team_label'])
        self.assertNotEqual(assigned.loc['001','team_label'], assigned.loc['003','team_label'])

        # The normalized objective path must support every objective together too.
        cfg['normalize_objectives'] = True
        team_builder.run(cfg, log=self.logs.append, overwrite=True)
        stats = pd.read_excel(cfg['output_excel'], sheet_name='TeamStats')
        self.assertTrue(stats['check_all_ok'].all())
        assigned = pd.read_excel(cfg['output_excel'],sheet_name='Assignments',dtype={'id':str}).set_index('id')
        self.assertEqual(assigned.loc['001','team_label'], 'A-T01')
        self.assertNotEqual(assigned.loc['001','team_label'], assigned.loc['003','team_label'])

    def test_fallback_ids_missing_values_and_ambiguous_aliases(self):
        cfg = self.config(); cfg['fallback_id_col'] = 'email'
        df = pd.DataFrame({'id':['a',None,'c','d'],'email':['a@x','b@x','c@x','d@x'],'Block':['A']*4})
        df.to_excel(cfg['input_excel'],index=False)
        team_builder.run(cfg,log=self.logs.append)
        final = pd.read_excel(cfg['output_excel'],sheet_name='Assignments')
        self.assertIn('b@x',final['id'].tolist())
        df.loc[1,'email'] = 'a'
        with self.assertRaises(ValueError):
            team_builder.build_student_key_lookup(df,'id','email')
        self.assertEqual(team_builder.normalize_str(pd.NA),'')

    def test_force_team_wrong_block_and_unknown_exception_rejected(self):
        cfg = self.config()
        pd.DataFrame({'id':['a','b','c','d'],'Block':['A']*4}).to_excel(cfg['input_excel'],index=False)
        for student,label in [('a','B-T01'),('unknown','A-T01')]:
            path = self.csv({'type':['force_team'],'student_a':[student],'team_label':[label]},'exceptions.csv')
            cfg['exceptions'] = {'enabled':True,'csv_path':str(path)}
            with self.assertRaises(ValueError):
                team_builder.run(cfg,log=self.logs.append)
        self.assertFalse(Path(cfg['output_excel']).exists())

    def test_config_paths_resolved_against_config_directory(self):
        cfg = self.config(); cfg['input_excel'] = 'students.xlsx'; cfg['output_excel'] = 'output.xlsx'
        cfg['exceptions'] = {'enabled':False,'csv_path':'exceptions.csv'}
        path = self.root/'config.json'; path.write_text(json.dumps(cfg))
        with patch('core.team_builder.run') as run:
            team_builder.main(str(path))
        resolved = run.call_args.args[0]
        base = self.root.resolve()
        self.assertEqual(Path(resolved['input_excel']), base / 'students.xlsx')
        self.assertEqual(Path(resolved['output_excel']), base / 'output.xlsx')
        self.assertEqual(Path(resolved['exceptions']['csv_path']), base / 'exceptions.csv')

    def test_multi_column_blocks_have_distinct_labels_and_accept_legacy_exceptions(self):
        cfg = self.config()
        cfg['block_cols'] = ['Block', 'Section']
        pd.DataFrame({'id': list('abcdefghijklmnop'), 'Block': ['A-B'] * 8 + ['A'] * 8,
                      'Section': ['C'] * 8 + ['B-C'] * 8}).to_excel(cfg['input_excel'], index=False)
        path = self.csv({'type': ['force_team'] * 4, 'student_a': ['a', 'b', 'i', 'j'],
                         'team_label': ['A-B-C-T01', 'A-B-C-T02', 'A-B%2DC-T01', 'A-B%2DC-T02']},
                        'exceptions.csv')
        cfg['exceptions'] = {'enabled': True, 'csv_path': str(path)}
        team_builder.run(cfg, log=self.logs.append)
        assignments = pd.read_excel(cfg['output_excel'], sheet_name='Assignments').set_index('id')
        self.assertEqual(assignments.loc[['a', 'b', 'i', 'j'], 'team_label'].tolist(),
                         ['A%2DB-C-T01', 'A%2DB-C-T02', 'A-B%2DC-T01', 'A-B%2DC-T02'])

    def test_current_label_takes_precedence_over_another_blocks_legacy_alias(self):
        cfg = self.config()
        cfg['block_cols'] = ['Block', 'Section']
        pd.DataFrame({'id': list('abcdefgh'), 'Block': ['A-B'] * 4 + ['A%2DB'] * 4,
                      'Section': ['C'] * 8}).to_excel(cfg['input_excel'], index=False)
        path = self.csv({'type': ['force_team'], 'student_a': ['e'],
                         'team_label': ['A%2DB-C-T01']}, 'exceptions.csv')
        cfg['exceptions'] = {'enabled': True, 'csv_path': str(path)}
        with self.assertRaisesRegex(ValueError, "does not target the student's block"):
            team_builder.run(cfg, log=self.logs.append)
        self.assertFalse(Path(cfg['output_excel']).exists())

        self.csv({'type': ['force_team'] * 2, 'student_a': ['a', 'e'],
                  'team_label': ['A%2DB-C-T01', 'A%252DB-C-T01']}, 'exceptions.csv')
        team_builder.run(cfg, log=self.logs.append)
        assignments = pd.read_excel(cfg['output_excel'], sheet_name='Assignments').set_index('id')
        self.assertEqual(assignments.loc[['a', 'e'], 'team_label'].tolist(),
                         ['A%2DB-C-T01', 'A%252DB-C-T01'])


class GuiTests(TempTest):
    def app(self):
        app = object.__new__(gui.App)
        app.q = queue.Queue(); app._busy = False; app._run_buttons = [Mock()]
        app.root = Mock(); app._log = self.logs.append
        return app

    def test_settings_do_not_save_or_restore_tokens_and_scrub_legacy(self):
        settings = self.root/'user'/'settings.json'; legacy = self.root/'settings.json'
        legacy.write_text(json.dumps({'up_auth':'secret','up_course':'123'}))
        with patch.object(gui,'SETTINGS_FILE',settings), patch.object(gui,'LEGACY_SETTINGS_FILE',legacy):
            restored = gui.load_settings()
            self.assertEqual(restored, {'up_course':'123'})
            self.assertNotIn('secret',legacy.read_text())
            gui.save_settings({'up_auth':'secret','up_course':'123','up_assign':'456'})
            self.assertNotIn('secret',settings.read_text())

    def test_runner_serializes_jobs_keeps_stdout_and_blocks_close(self):
        app = self.app(); release = threading.Event(); started = threading.Event()
        calls = []
        def work():
            started.set(); release.wait(3); calls.append('done')
        stdout = sys.stdout
        app._run(work)
        try:
            self.assertTrue(started.wait(2))
            app._run(lambda: calls.append('wrong'))
            self.assertIs(sys.stdout,stdout)
            with patch('app.main.messagebox.showinfo') as info:
                app._on_close(); info.assert_called_once(); app.root.destroy.assert_not_called()
        finally:
            release.set()
        deadline = time.monotonic()+3
        while app._busy and time.monotonic()<deadline:
            app._drain(); time.sleep(.01)
        self.assertFalse(app._busy)
        self.assertEqual(calls,['done'])

    def test_worker_confirmation_is_handled_on_main_thread(self):
        app = self.app(); answers = []
        app._run(lambda: answers.append(app._ask('Confirm','Proceed?')))
        with patch('app.main.messagebox.askyesno',return_value=False) as ask:
            deadline = time.monotonic()+3
            while app._busy and time.monotonic()<deadline:
                app._drain(); time.sleep(.01)
            ask.assert_called_once()
        self.assertEqual(answers,[False])

    def test_upload_snapshots_browsed_folders_before_worker(self):
        app = self.app()
        app._save_upload_fields = Mock()
        app.up_paths = Mock()
        app.up_paths.get.return_value = ("sample rubrics", "sample feedback")
        for key, value in (("up_course", "10"), ("up_auth", "token"), ("up_assign", "20"),
                           ("up_grade", "grades.csv"), ("up_files_only", True)):
            setattr(app, key, Mock(get=Mock(return_value=value)))
        jobs = []
        app._run = jobs.append
        app._ask = Mock(return_value=False)
        app._do_upload()
        app.up_paths.get.side_effect = AssertionError("Tk list read in worker")
        with patch("app.main.QuercusCourse") as course:
            jobs[0]()
            course.return_value.prepare_upload.assert_called_once_with(
                "20", "grades.csv", True, [Path("sample rubrics"), Path("sample feedback")]
            )


if __name__ == '__main__':
    unittest.main()
