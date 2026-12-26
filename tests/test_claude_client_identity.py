"""Authenticated usage requests identify the quota plugin, not a vendor CLI."""
import tempfile
import unittest
from unittest import mock
from quota_providers import builtin


def setUpModule():  # noqa: N802 - unittest hook
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    # the Anthropic locks and cooldown default to the plugin dir
    state = mock.patch.object(builtin, "_shared_state_home", return_value=home.name)
    state.start()
    unittest.addModuleCleanup(state.stop)


class UsageClientIdentityTests(unittest.TestCase):
    def test_usage_request_identifies_the_plugin(self):
        with mock.patch.object(builtin, 'urlopen_no_redirect', side_effect=OSError('synthetic transport')) as opener:
            builtin._request_anthropic_usage('synthetic-access-token')
        request = opener.call_args.args[0]
        self.assertEqual(request.get_header('User-agent'), 'hermes-quota-plugin/2.11.0')
        self.assertNotIn('claude-code', request.get_header('User-agent'))
