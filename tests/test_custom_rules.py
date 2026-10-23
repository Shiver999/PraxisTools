"""Custom rule validation, solver behavior, reporting and editor regressions."""

import os
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from core import team_builder
from core.custom_rules import BEHAVIORS, prepare_rules, rule_report


class CustomRuleTests(unittest.TestCase):
    def setUp(self):
        self.df = pd.DataFrame({'id':[f's{i}' for i in range(8)], 'Block':['A']*8,
                                'Category':['A']*4+['B']*4, 'Score':[40]*4+[60]*4})
        self.cfg = {'id_col':'id','block_cols':['Block'],'normalize_objectives':True,
                    'constraints':{'team_sizes_allowed':[4]},'objectives':{},
                    'solver_num_workers':1,'solver_max_time_seconds':5}
        self.exceptions = pd.DataFrame(columns=['type','student_a','student_b','team_label','weight'])

    def rule(self, behavior='count_exact', mode='hard', **kwargs):
        return {'name':'Example', 'col':'Category','behavior':behavior,'mode':mode,
                'limit':2,'values':['A'],'weight':4,**kwargs}

    def solve(self, rules):
        cfg = {**self.cfg,'custom_rules':rules}
        return team_builder.solve_block(self.df, cfg, self.exceptions, ('A',))

    def test_all_behaviors_as_hard_and_soft_rules(self):
        for mode in ('hard','soft'):
            for behavior in BEHAVIORS:
                numeric = behavior.startswith('average')
                limit = 50 if numeric else (1 if behavior in ('count_not_exact','distinct_max') else 2)
                rule = self.rule(behavior,mode,col='Score' if numeric else 'Category',limit=limit)
                with self.subTest(mode=mode,behavior=behavior):
                    final = self.solve([rule])
                    report = rule_report(final,{**self.cfg,'custom_rules':[rule]})
                    self.assertTrue(report['Satisfied'].all())
                    self.assertEqual(len(final),8)
                    self.assertEqual(len(report),2)

    def test_case_insensitive_any_matching_value(self):
        rule = self.rule(limit=4,values=[' a ','b'])
        report = rule_report(self.solve([rule]),{**self.cfg,'custom_rules':[rule]})
        self.assertTrue(report['Actual'].eq(4).all())

    def test_invalid_definitions_and_data_rejected_before_solving(self):
        for changes in ({'col':'Missing'}, {'mode':'invalid'}, {'behavior':'eval'},
                        {'limit':-1}, {'limit':1.5}, {'values':[]}, {'values':['']},
                        {'mode':'soft','weight':-1}, {'mode':'soft','weight':'nan'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                prepare_rules(self.df,[self.rule(**changes)])
        bad = self.df.copy(); bad.loc[0,'Category'] = None
        with self.assertRaisesRegex(ValueError,'blank'):
            prepare_rules(bad,[self.rule()])
        with self.assertRaisesRegex(ValueError,'unique'):
            prepare_rules(self.df,[self.rule(),self.rule()])
        self.assertEqual(prepare_rules(self.df,[{'enabled':False}]),[])

    def test_numeric_rules_reject_missing_invalid_and_excess_precision(self):
        rule = self.rule('average_exact',col='Score',limit=50)
        for value in (None,'not a number',float('inf'),12.3456):
            df = self.df.astype({'Score':object}); df.loc[0,'Score'] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                prepare_rules(df,[rule])
        with self.assertRaises(ValueError):
            prepare_rules(self.df,[{**rule,'limit':'50.0001'}])

    def test_impossible_hard_rule_names_are_reported_not_relaxed(self):
        with self.assertRaisesRegex(RuntimeError,'Impossible rule'):
            self.solve([self.rule('count_min',name='Impossible rule',limit=5)])

    def test_unreachable_soft_target_is_allowed_and_reported(self):
        rule = self.rule('count_min','soft',limit=5)
        report = rule_report(self.solve([rule]),{**self.cfg,'custom_rules':[rule]})
        self.assertFalse(report['Satisfied'].any())
        self.assertTrue(report['Deviation'].ge(1).all())

    def test_never_exactly_soft_target_outside_range(self):
        rule = self.rule('count_not_exact','soft',limit=10)
        report = rule_report(self.solve([rule]),{**self.cfg,'custom_rules':[rule]})
        self.assertTrue(report['Satisfied'].all())

    def test_custom_priority_controls_tradeoff(self):
        together = self.rule('distinct_max','soft',name='Together',limit=1,weight=16)
        diverse = self.rule('distinct_min','soft',name='Diverse',limit=2,weight=1)
        final = self.solve([together,diverse])
        self.assertTrue(final.groupby('team_label')['Category'].nunique().eq(1).all())
        together['weight'] = 1; diverse['weight'] = 16
        final = self.solve([together,diverse])
        self.assertTrue(final.groupby('team_label')['Category'].nunique().eq(2).all())

    def test_hard_custom_rule_wins_over_conflicting_soft_priority(self):
        hard = self.rule('distinct_max',name='Together',limit=1)
        soft = self.rule('distinct_min','soft',name='Diverse',limit=2,weight=16)
        self.assertTrue(self.solve([hard,soft]).groupby('team_label')['Category'].nunique().eq(1).all())

    def test_exact_numeric_average_with_negative_values_and_mixed_team_sizes(self):
        self.df = pd.DataFrame({'id':[f's{i}' for i in range(7)], 'Score':[-3,-2,-1,0,1,2,3]})
        self.cfg['constraints']['team_sizes_allowed'] = [3,4]
        rule = self.rule('average_exact',col='Score',limit=0)
        final = self.solve([rule])
        self.assertEqual(sorted(final.groupby('team_label').size()),[3,4])
        self.assertTrue(final.groupby('team_label')['Score'].mean().eq(0).all())

    def test_decimal_targets_are_exact_without_silent_rounding(self):
        self.df['Score'] = [1.125]*4+[3.125]*4
        rule = self.rule('average_exact',col='Score',limit='2.125')
        final = self.solve([rule])
        self.assertTrue(final.groupby('team_label')['Score'].mean().eq(2.125).all())

    def test_reserved_output_columns_cannot_become_rule_inputs(self):
        self.df['team_label'] = 'old'
        with self.assertRaisesRegex(ValueError,'Generated'):
            prepare_rules(self.df,[self.rule(col='team_label')])

    def test_full_workbook_includes_custom_rule_audit(self):
        preferred = Path(os.environ.get('LOCALAPPDATA',''))/'Temp'/'opencode'
        with tempfile.TemporaryDirectory(dir=preferred if preferred.is_dir() else None) as temp:
            folder = Path(temp)
            self.df.to_excel(folder/'input.xlsx',index=False)
            cfg = {**self.cfg,'input_excel':str(folder/'input.xlsx'),'output_excel':str(folder/'out.xlsx'),
                   'custom_rules':[self.rule(),self.rule('count_min','soft',name='Aspirational',limit=5)]}
            team_builder.run(cfg,log=lambda _:None)
            sheets = pd.read_excel(folder/'out.xlsx',sheet_name=None)
            self.assertIn('CustomRules',sheets)
            self.assertEqual(len(sheets['CustomRules']),4)
            self.assertTrue(sheets['TeamStats']['check_custom_ok'].all())
            self.assertTrue(sheets['TeamStats']['check_all_ok'].all())
            soft = sheets['CustomRules'].query("Mode == 'soft'")
            self.assertFalse(soft['Satisfied'].any())


class CustomRuleWidgetTests(unittest.TestCase):
    def setUp(self):
        from app.custom_rules import CustomRulesEditor
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk display unavailable: {exc}')
        self.root.withdraw(); self.addCleanup(self.root.destroy)
        self.editor = CustomRulesEditor(self.root,tk.BooleanVar(self.root,value=False))

    def test_editor_column_choices_type_switching_and_export(self):
        self.editor.set_columns(['Category','Score'])
        row = self.editor.add_row(); row['col'].set('Category')
        row['values'].set('A,"B, C"'); row['limit'].set('2')
        self.assertEqual(tuple(row['column_widget']['values']),('Category','Score'))
        self.assertEqual(row['priority'].winfo_manager(),'')
        exported = self.editor.values()[0]
        self.assertEqual(exported['values'],['A','B, C'])
        self.assertEqual(exported['mode'],'hard')
        row['mode'].set('Soft objective'); row['weight'].set('16')
        self.assertEqual(row['priority'].winfo_manager(),'grid')
        self.assertEqual(self.editor.values()[0]['weight'],16)
        row['behavior'].set(BEHAVIORS['average_exact'][0]); row['col'].set('Score')
        self.assertEqual(str(row['value_entry']['state']),'disabled')
        self.assertEqual(self.editor.values()[0]['values'],[])

    def test_disable_remove_and_reloading_column_choices(self):
        row = self.editor.add_row()
        row['enabled'].set(False)
        self.assertEqual(self.editor.values(),[])
        self.editor.set_columns(['New'])
        self.assertEqual(tuple(row['column_widget']['values']),('New',))
        self.editor.remove_row(row['frame'])
        self.assertEqual(self.editor.rows,[])

    def test_behavior_descriptions_update_with_behavior_and_rule_type(self):
        from app.custom_rules import BEHAVIOR_HELP
        row = self.editor.add_row()
        self.assertEqual(set(BEHAVIOR_HELP),set(BEHAVIORS))
        for code, (label, _, _) in BEHAVIORS.items():
            row['behavior'].set(label)
            self.assertTrue(row['help'].get().startswith(BEHAVIOR_HELP[code]))
            self.assertIn('Hard: every team',row['help'].get())
        row['mode'].set('Soft objective')
        self.assertIn('Soft: penalize violations; not guaranteed',row['help'].get())

    def test_full_gui_export_and_async_column_loader(self):
        from app import main as gui
        with patch('app.main.load_settings',return_value={}), patch('app.main.load_api_key',return_value=''):
            app = gui.App(self.root)
        row = app.tm_custom.add_row(); row['col'].set('Category'); row['values'].set('A')
        self.assertEqual(len(app._teams_config()['custom_rules']),1)
        app.tm_input.set('synthetic.xlsx'); app.tm_sheet.set('Survey')
        jobs = []; app._run = jobs.append
        app._load_team_columns()
        with patch('app.main.pd.read_excel',return_value=pd.DataFrame(columns=['Category','Score'])) as read:
            jobs[0]()
            self.assertEqual(read.call_args.kwargs['sheet_name'],'Survey')
            self.assertEqual(read.call_args.kwargs['nrows'],0)
        app._drain()
        self.assertEqual(app.tm_custom.columns,['Category','Score'])
        app.tm_input.set('different.xlsx')
        self.assertEqual(app.tm_custom.columns,[])
        app.q.put(('team_columns',('synthetic.xlsx','Survey',['Stale'])))
        app._drain()
        self.assertEqual(app.tm_custom.columns,[])


if __name__ == '__main__':
    unittest.main()
