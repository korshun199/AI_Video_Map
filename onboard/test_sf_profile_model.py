"""Проверки порядка записи и отказов на программной модели."""

import unittest
from sf_profile_model import simulate
from sf_profile_plan import make_plan
from test_sf_profile_plan import sample


class TransactionTest(unittest.TestCase):
    """Проверять лишь модель, не полётник."""

    def setUp(self):
        self.plan = make_plan(sample(), 'test')

    def test_apply_and_order(self):
        result = simulate(self.plan)
        self.assertEqual(result['result'], 'applied_model_only')
        names = [e[1] for e in result['events']]
        self.assertEqual(names, ['RC_OPTIONS', 'FLTMODE_GCSBLOCK', 'FLTMODE1', 'FLTMODE_CH'])

    def test_failure_restores_in_reverse(self):
        result = simulate(self.plan, fail_at='FLTMODE_CH')
        self.assertEqual(result['result'], 'restored_model_only')
        self.assertEqual([x[1] for x in result['events'] if x[0] == 'restore'],
                         ['FLTMODE1', 'FLTMODE_GCSBLOCK', 'RC_OPTIONS'])

    def test_failed_restore_is_not_success(self):
        result = simulate(self.plan, fail_at='FLTMODE_CH', fail_restore='RC_OPTIONS')
        self.assertEqual(result['result'], 'restore_incomplete_model')
        self.assertEqual(result['values']['RC_OPTIONS'], 34)


if __name__ == '__main__':
    unittest.main()
