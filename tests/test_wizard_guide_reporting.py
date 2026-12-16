"""Keep guide discovery, developer-mode truth and consent in the shipped bundle."""
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1] / 'system-skills/wizard-guide/SKILL.md'


def test_guide_keeps_onboarding_and_problem_activation():
    description = next(line for line in GUIDE.read_text().splitlines() if line.startswith('description:'))
    for trigger in ('what you can do', 'first chat', 'Wizard problem', 'change or fix'):
        assert trigger in description


def test_guide_loads_for_one_way_alerts():
    description = next(line for line in GUIDE.read_text().splitlines() if line.startswith('description:'))
    for trigger in ('alert', 'job finished', 'watcher'):
        assert trigger in description
    text = GUIDE.read_text()
    assert '## Alerts and notifications' in text
    assert 'deliver: notification' in text


def test_developer_mode_follows_branch_without_promising_automatic_rebases():
    text = GUIDE.read_text()
    developer = next(line for line in text.splitlines() if line.startswith('3. **Developer mode**'))
    for promise in ('named branch or fork', 'manually updated', "owner's explicit yes"):
        assert promise in developer
    assert 'merged onto each update' not in text


def test_guide_checks_installed_tweak_capabilities_before_using_them():
    text = GUIDE.read_text()
    assert 'Check the installed version' in text
    assert 'do not invent a missing API or setting' in text


def test_problem_report_keeps_two_try_stop_consent_and_public_fallback():
    text = GUIDE.read_text().split("### When you can't fix a Wizard problem", 1)[1]
    for required in ('two fix attempts', 'stop trying', 'Send nothing without their OK',
                     'no messages, chat text', 'passwords, keys or tokens',
                     'https://github.com/humanitylabs-org/wizard-ux/issues/new?',
                     'both URL-encoded', '1,500 characters',
                     'whoever set up their Wizard', 'still only after their OK'):
        assert required in text
    assert 'wizard-os/issues/new' not in text
    assert 'not confirmation that an issue was filed' in text
    assert 'This report will be public on GitHub, where anyone can read it.' in text
    assert 'do not create a public link or submit it' in text
    assert text.index('This report will be public') < text.index('https://github.com/')


def test_owned_app_changes_do_not_require_wizard_developer_mode():
    text = GUIDE.read_text()
    assert "owner's own app server or stored data do not require Wizard developer mode" in text
    assert text.index('If it is an app the owner built with you') < text.index('Wizard has three levels')
    scope = text.split('## Changing or fixing Wizard itself', 1)[1].split('Wizard has three levels', 1)[0]
    assert "Apps installed from the Store or shipped with Wizard are Wizard's parts and follow the levels below" in scope
    assert '`skin.css` and `skin.js` changes always follow My skin and Tweaks below, including activation and installed-API checks' in scope


def test_idea_and_code_contributions_require_privacy_and_public_consent():
    text = GUIDE.read_text().split('### Proposing a change for everyone', 1)[1].split("### When you can't fix", 1)[0]
    for required in ('never paste the whole `skin.js`', 'This report will be public on GitHub',
                     'privacy-scrub the code and metadata', 'which GitHub account will publish it',
                     'use the private handoff if they decline public sharing'):
        assert required in text
    assert text.index('This report will be public') < text.index('pull request')


def test_problem_report_prefers_the_feedback_app_and_points_at_its_status():
    text = GUIDE.read_text().split("### When you can't fix a Wizard problem", 1)[1]
    for required in ('Feedback app is installed', '`feedback_send`', 'still only after their OK',
                     'check its status in **Feedback**', 'that is his OK'):
        assert required in text
    assert text.index('This report will be public') < text.index('Feedback app is installed')
