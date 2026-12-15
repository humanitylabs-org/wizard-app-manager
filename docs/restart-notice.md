# Restart notice (wizard-os#1650)

Before a planned restart the App Manager tells the Agent Service (`POST /wizard/v1/restart-notice`, see
wizard-agent-service docs/restart-notice.md), so the shell says "Oscar is restarting · System update · usually back
in about 2 min" while the box is gone (switch `wizard/restart-notice` in wizard-ux) instead of "Reconnecting…".

- `wam hermes update`: "Hermes update" (about 60 s) right before the gateway restart, cleared once Hermes answers.
- Quiet reboot (`wam maintain`, quiet_reboot auto): "System update" (about 2 min) right before the root helper reboots.
- An Agent Service restart or update through the graceful gate (`wam app restart|update wizard-agent-service`): the
  notice ("Update" for an update) goes out once the gate lets the restart go.
- Any shutdown or reboot: the user unit `wizard-restart-notice.service` (installed by the nightly `wam maintain run`,
  or `wam restart-notice hook`) runs `wam restart-notice shutdown` as it stops: "System update" when
  /run/reboot-required exists, else "System restart", then waits 4 s so open apps read it.
- By hand: `wam restart-notice announce --what system|hermes|agent-service|wizardos|app --reason TEXT --expect SECONDS`,
  `wam restart-notice clear`.

A reboot stops docker at the same time as this unit, so the Agent Service itself keeps answering 3 s after its
SIGTERM with the notice and wakes waiting apps at once (wizard-agent-service docs/restart-notice.md). A WizardOS
update is already told to the shell by the App Manager's update status (`updating`), which the shell's switch turns
into the same restarting line.

All best effort: an Agent Service without the route (404) or one that is already gone changes nothing, and a notice
nobody clears lapses on the service by itself.
