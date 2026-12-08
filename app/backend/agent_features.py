"""Deployment controls for new Agent work."""
import os


FLAGS = {
    'compare-reports': 'AGENT_COMPARE_ENABLED',
    'report-investigation': 'REPORT_INVESTIGATION_ENABLED',
    'prepare-followup': 'AGENT_FOLLOWUP_ENABLED',
    'health-inbox': 'HEALTH_INBOX_ENABLED',
}


def enabled(feature):
    return os.getenv(FLAGS[feature], '0' if feature == 'report-investigation' else '1') == '1'


def available_features():
    return {feature: enabled(feature) for feature in FLAGS}
