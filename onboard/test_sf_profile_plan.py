"""Проверки сухого профиля SF без полётника."""

import copy
import unittest
import sf_profile_plan as profile


def sample():
    """Создать минимальный полный снимок без данных устройства."""
    values = dict(profile.CANDIDATE, FLTMODE_CH=0, FLTMODE1=0,
                  FLTMODE_GCSBLOCK=0, RC_OPTIONS=32, RC5_OPTION=153,
                  RC_OVERRIDE_TIME=3, RC6_REVERSED=0, FS_THR_ENABLE=0, BATT_MONITOR=0)
    rows = [{'index': i, 'name': name, 'type': 9, 'value': float(value)}
            for i, (name, value) in enumerate(values.items())]
    return {'version': 1, 'count': len(rows), 'params': rows}


class PlanTest(unittest.TestCase):
    """Проверить неполный снимок, точные изменения и исходные значения."""

    def test_only_intended_parameters_and_restore(self):
        data = sample()
        original = copy.deepcopy(data)
        plan = profile.make_plan(data, 'digest')
        self.assertEqual(data, original)
        values = {x['name']: x['proposed'] for x in plan['changes']}
        self.assertEqual(values, {'FLTMODE_CH': 6, 'FLTMODE1': 4,
                                  'FLTMODE_GCSBLOCK': 16777215, 'RC_OPTIONS': 34})
        self.assertEqual({x['name']: x['value'] for x in plan['restore']},
                         {'FLTMODE_CH': 0, 'FLTMODE1': 0, 'FLTMODE_GCSBLOCK': 0, 'RC_OPTIONS': 32})
        self.assertFalse(plan['flight_ready'])
        self.assertEqual(plan['mode'], 'DRY_RUN_ONLY')

    def test_missing_or_duplicate_rejected(self):
        data = sample()
        data['params'].pop()
        with self.assertRaises(ValueError): profile.make_plan(data, 'digest')
        data = sample()
        data['params'][1]['name'] = data['params'][0]['name']
        with self.assertRaises(ValueError): profile.make_plan(data, 'digest')

    def test_reject_arm_mapping_change(self):
        data = sample()
        next(x for x in data['params'] if x['name'] == 'RC5_OPTION')['value'] = 0
        with self.assertRaises(ValueError): profile.make_plan(data, 'digest')


if __name__ == '__main__':
    unittest.main()
