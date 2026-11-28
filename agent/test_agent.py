import os
import unittest
from unittest.mock import patch


with patch.dict(os.environ, {
    'MIKROTIK_HOST': '192.0.2.1',
    'MIKROTIK_USERNAME': 'agent',
    'MIKROTIK_PASSWORD': 'test-password',
    'DJANGO_BASE_URL': 'https://isp.example.test',
    'MIKROTIK_AGENT_API_KEY': 'test-token',
}):
    from agent import agent as mikrotik_agent


class FakeResource:
    def __init__(self):
        self.rows = []

    def __iter__(self):
        return iter(self.rows)

    def add(self, **fields):
        row = {'.id': f'*{len(self.rows) + 1}', **fields}
        self.rows.append(row)
        return row

    def update(self, **fields):
        for row in self.rows:
            if row['.id'] == fields['.id']:
                row.update(fields)
                return row
        raise LookupError(fields['.id'])

    def remove(self, row_id):
        self.rows = [row for row in self.rows if row['.id'] != row_id]


class FakeRouterAPI:
    def __init__(self):
        self.secret = FakeResource()
        self.active_pppoe = FakeResource()
        self.requested_paths = []

    def path(self, *parts):
        self.requested_paths.append(parts)
        if parts == ('ppp', 'secret'):
            return self.secret
        if parts == ('ppp', 'active'):
            return self.active_pppoe
        raise AssertionError(f'Unexpected RouterOS path: {parts}')


class PPPoEAgentJobTests(unittest.TestCase):
    def test_create_secret_is_idempotent_without_requiring_hotspot(self):
        api = FakeRouterAPI()
        job = {
            'job_type': 'CREATE_PPPOE_SECRET',
            'payload': {
                'username': 'isp-2-42',
                'password': 'secret',
                'profile_name': 'residential',
            },
        }

        self.assertIn('created/updated', mikrotik_agent.run_job(api, job))
        self.assertIn('created/updated', mikrotik_agent.run_job(api, job))

        self.assertEqual(len(api.secret.rows), 1)
        self.assertEqual(api.secret.rows[0]['name'], 'isp-2-42')
        self.assertEqual(api.secret.rows[0]['service'], 'pppoe')
        self.assertEqual(api.secret.rows[0]['profile'], 'residential')
        self.assertNotIn(('ip', 'hotspot', 'user'), api.requested_paths)
        self.assertNotIn(('ip', 'hotspot', 'active'), api.requested_paths)


if __name__ == '__main__':
    unittest.main()
