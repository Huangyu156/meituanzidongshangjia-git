"""定时任务模块测试。"""

import unittest
from unittest.mock import MagicMock, patch

from meituan_lister.accounts import AccountsConfig, PolicyConfig
from meituan_lister.schedule import ScheduleState, schedule_status, stop_schedule


class ScheduleStateTests(unittest.TestCase):
    def test_initial_state_is_inactive(self):
        state = ScheduleState()
        self.assertFalse(state.enabled)
        self.assertFalse(state.running)
        self.assertEqual(state.cron_expr, "")
        self.assertEqual(state.last_trigger, 0.0)
        self.assertIsNone(state._task)
        self.assertIsNone(state._stop_event)

    def test_is_active_returns_false_when_no_task(self):
        state = ScheduleState()
        state.enabled = True
        self.assertFalse(state.is_active())

    def test_stop_schedule_disables_state(self):
        stop_schedule()
        # After stop, the module-level state should be disabled
        status = schedule_status()
        self.assertFalse(status["enabled"])


class ScheduleStatusTests(unittest.TestCase):
    def test_status_returns_dict(self):
        status = schedule_status()
        self.assertIsInstance(status, dict)
        self.assertIn("enabled", status)
        self.assertIn("running", status)
        self.assertIn("cron", status)
        self.assertIn("next_trigger", status)


class ScheduleConfigParsingTests(unittest.TestCase):
    def test_policy_config_parses_schedule_fields(self):
        """验证 PolicyConfig 能正确解析定时相关字段。"""
        policy = PolicyConfig(
            on_login_failure="skip",
            schedule_enabled=True,
            schedule_cron="0 9 * * 1-5",
        )
        self.assertTrue(policy.schedule_enabled)
        self.assertEqual(policy.schedule_cron, "0 9 * * 1-5")

    def test_policy_config_defaults(self):
        """验证默认值正确。"""
        policy = PolicyConfig()
        self.assertFalse(policy.schedule_enabled)
        self.assertEqual(policy.schedule_cron, "")

    def test_accounts_config_with_schedule(self):
        """验证 AccountsConfig 能携带定时配置。"""
        config = AccountsConfig(
            accounts=(),
            policy=PolicyConfig(
                schedule_enabled=True,
                schedule_cron="30 8 * * *",
            ),
        )
        self.assertTrue(config.policy.schedule_enabled)
        self.assertEqual(config.policy.schedule_cron, "30 8 * * *")


if __name__ == "__main__":
    unittest.main()