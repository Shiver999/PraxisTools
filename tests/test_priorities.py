"""Priority semantics, bounds, solver tradeoffs, and actual Tk widgets."""

import itertools
import unittest
from unittest.mock import patch

import pandas as pd

from core import team_builder
from core.objectives import (ObjectiveScores, PRIORITY_WEIGHTS, categorical_bounds,
                             pair_bounds, weight_value)


class NormalizationTests(unittest.TestCase):
    def test_equal_normalized_improvements_have_equal_contributions(self):
        scores = ObjectiveScores(normalized=True)
        scores.add(50, 4, 0, 100)
        scores.add(5000, 4, 0, 10000)
        scores.add(-5, 4, -10, 0)
        self.assertEqual(scores.terms, [2, 2, 2])
        scores.add(100, 8, 0, 100)
        self.assertEqual(scores.terms[-1], 8)

    def test_constant_and_disabled_scores_do_not_contribute(self):
        scores = ObjectiveScores(normalized=True)
        scores.add(7, 16, 7, 7)
        scores.add(5, 0, 0, 10)
        self.assertEqual(scores.terms, [])

    def test_legacy_scores_preserve_raw_weighting(self):
        scores = ObjectiveScores()
        scores.add(50, 4, 0, 100)
        scores.add(-5, 2, -10, 0)
        self.assertEqual(scores.terms, [200, -10])

    def test_invalid_weights_rejected(self):
        for weight in ('', 'high', -1, float('nan'), float('inf'), None):
            with self.subTest(weight=weight), self.assertRaises(ValueError):
                weight_value(weight)
        self.assertEqual(weight_value('2.5'), 2.5)

    def test_data_aware_bounds_cover_every_assignment(self):
        for capacities in ([4, 4], [3, 5], [2, 3]):
            n = sum(capacities)
            for categories in (['A']*n, ['A']*(n//2)+['B']*(n-n//2),
                               ['A','B','C']+['']*(n-3), ['']*n):
                counts = [categories.count(c) for c in set(categories) if c]
                cat_low, cat_high = categorical_bounds(counts, capacities)
                pair_low, pair_high = pair_bounds(counts, capacities)
                for first in itertools.combinations(range(n), capacities[0]):
                    teams = (first, [i for i in range(n) if i not in first])
                    cat_score = sum(len({categories[i] for i in team if categories[i]}) for team in teams)
                    pair_score = sum(sum(categories[i] == c for i in team) *
                                     (sum(categories[i] == c for i in team)-1)
                                     for team in teams for c in set(categories) if c)
                    self.assertLessEqual(cat_low, cat_score)
                    self.assertLessEqual(cat_score, cat_high)
                    self.assertLessEqual(pair_low, pair_score)
                    self.assertLessEqual(pair_score, pair_high)

    def test_higher_priority_changes_real_solver_tradeoff(self):
        df = pd.DataFrame({'id':[f's{i}' for i in range(8)], 'On Campus':[True]*8,
                           'Residence':['A']*4+['B']*4})
        exceptions = pd.DataFrame(columns=['type','student_a','student_b','team_label','weight'])
        cfg = {'id_col':'id','normalize_objectives':True,'solver_num_workers':1,
               'solver_max_time_seconds':5,'constraints':{'team_sizes_allowed':[4]},
               'objectives':{'on_campus_residence_match':{'enabled':True,'weight':16},
                             'categorical_spread':[{'col':'Residence','weight':1}]}}
        matched = team_builder.solve_block(df, cfg, exceptions, ('A',))
        self.assertTrue(matched.groupby('team_label')['Residence'].nunique().eq(1).all())
        cfg['objectives']['on_campus_residence_match']['weight'] = 1
        cfg['objectives']['categorical_spread'][0]['weight'] = 16
        spread = team_builder.solve_block(df, cfg, exceptions, ('A',))
        self.assertTrue(spread.groupby('team_label')['Residence'].nunique().eq(2).all())
        self.assertTrue(spread.groupby('team_label').size().eq(4).all())

    def test_invalid_normalization_mode_rejected(self):
        with self.assertRaisesRegex(ValueError,'normalize_objectives'):
            team_builder.validate_input(pd.DataFrame({'id':['a']}), {
                'constraints':{'team_sizes_allowed':[4]},'normalize_objectives':'false'})


class PriorityWidgetTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from app.priority import ObjectiveList, PriorityControl
        self.tk = tk
        self.PriorityControl = PriorityControl
        self.ObjectiveList = ObjectiveList
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk display unavailable: {exc}')
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.weight = tk.StringVar(self.root, value='4')
        self.advanced = tk.BooleanVar(self.root, value=False)
        self.enabled = tk.BooleanVar(self.root, value=True)

    def test_five_levels_snap_and_show_plain_language(self):
        control = self.PriorityControl(self.root, self.weight, self.advanced, self.enabled)
        control.pack(); self.root.update()
        self.assertEqual(control.caption.get(),'Medium')
        self.assertEqual(control.numeric.winfo_manager(),'')
        for level, weight in enumerate(PRIORITY_WEIGHTS,1):
            control.scale.set(level)
            self.root.update()
            self.assertEqual(float(self.weight.get()), weight)
        control.scale.set(2.7); self.root.update()
        self.assertEqual(control.level.get(),3)
        self.assertEqual(self.weight.get(),'4')

    def test_advanced_custom_weight_is_not_overwritten_and_checkbox_disables(self):
        control = self.PriorityControl(self.root, self.weight, self.advanced, self.enabled)
        control.pack(); self.root.update()
        self.advanced.set(True)
        self.weight.set('2.5'); self.root.update()
        self.assertEqual(self.weight.get(),'2.5')
        self.assertEqual(control.caption.get(),'Custom priority')
        self.assertEqual(control.numeric.winfo_manager(),'grid')
        self.enabled.set(False); self.root.update()
        self.assertIn('Off',control.caption.get())
        self.assertTrue(control.scale.instate(['disabled']))

    def test_list_add_remove_disable_and_validation(self):
        widget = self.ObjectiveList(self.root,self.advanced,[('Pronouns',1)],'Spread categories')
        self.assertEqual(widget.values(),[{'col':'Pronouns','weight':1}])
        row = widget.add_row('Category',8)
        self.assertEqual(len(widget.values()),2)
        row['enabled'].set(False)
        self.assertEqual(len(widget.values()),1)
        row['enabled'].set(True); row['col'].set('Pronouns')
        with self.assertRaises(ValueError):
            widget.values()
        widget.remove_row(row['frame'])
        self.assertEqual(len(widget.values()),1)
        self.advanced.set(True)  # Removed rows must release shared-variable traces.

    def test_full_gui_exports_normalized_config_with_slider_weights(self):
        from app import main as gui
        with patch('app.main.load_settings',return_value={}), patch('app.main.load_api_key',return_value=''):
            app = gui.App(self.root)
        app.tm_res_w.set('16')
        app.tm_comm.set(False)
        app.tm_comm_w.set('invalid but disabled')
        app.tm_cat.rows[0]['enabled'].set(False)
        cfg = app._teams_config()
        self.assertIs(app.up_auth, app.st_auth)
        self.assertIs(app.up_course, app.st_course)
        self.assertTrue(cfg['normalize_objectives'])
        self.assertEqual(cfg['objectives']['on_campus_residence_match']['weight'],16)
        self.assertFalse(cfg['objectives']['off_campus_commute_match']['enabled'])
        self.assertEqual(cfg['objectives']['off_campus_commute_match']['weight'],0)
        self.assertEqual([r['col'] for r in cfg['objectives']['categorical_spread']],['BB','Pronouns'])
        self.assertEqual(cfg['exceptions']['prefer_pair_default_weight'],1)

    def test_every_builtin_team_rule_has_visible_wrapped_help(self):
        from tkinter import ttk
        from app import main as gui
        with patch('app.main.load_settings',return_value={}), patch('app.main.load_api_key',return_value=''):
            app = gui.App(self.root)
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)
        labels = [widget for widget in descendants(app.tab_teams) if isinstance(widget,ttk.Label)]
        for name, description in gui.TEAM_HELP.items():
            with self.subTest(item=name):
                matching = [label for label in labels if label.cget('text') == description]
                self.assertTrue(matching, f'Missing explanation for {name}')
                self.assertTrue(all(label.winfo_manager() == 'grid' for label in matching))
                self.assertTrue(all(int(label.cget('wraplength')) > 0 for label in matching))


if __name__ == '__main__':
    unittest.main()
