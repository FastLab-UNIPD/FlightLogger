# Claude tuning assistant

FlightLogger can host a small local server that lets Claude Code read the flight you have open
(overview, notes, tracking, spectra, actuators, vibration, parameters, plots, video frames) and
give PX4 tuning advice. Everything is read-only: Claude cannot change your log, project or
parameters.

## Install

```
.venv/bin/pip install -e ".[assistant]"
```

## Turn it on

1. In FlightLogger open **Tools > Claude assistant server**. It is off by default and the choice
   is remembered. The server listens on `127.0.0.1:8765` only (change with the settings key
   `claude_mcp_port`).
2. **Tools > Copy Claude Code setup command**, then paste it in a terminal (once):

   ```
   claude mcp add --scope user --transport http flightlogger http://127.0.0.1:8765/mcp
   ```
3. In Claude Code run `/mcp` and check that `flightlogger` is connected.
4. Open a log in FlightLogger. In Claude Code run the **Tuning review** prompt: MCP prompts
   appear as `/mcp__flightlogger__tuning_review` (type `/` to see the list). You can add a focus,
   for example "roll oscillation on landing". Or just ask a question in your own words.

You can add your own rules of thumb to `flightlogger/assistant/tuning_review.md` under
"## My rules". Personal instructions that should not go into the repository (for example where
Claude should publish its review, such as a Notion database) go in
`~/.config/flightlogger/tuning_review_local.md`: when that file exists, it is added to the end of
the prompt.

## Models and cost

Sonnet is a good default. Switch to Opus with `/model` for hard cases. Usage counts against your
Claude plan.

## What leaves your PC

Whatever Claude reads: tool results (numbers, parameters, notes, topic names), plot images and
video frames it asks for. They are sent to Anthropic as part of the conversation. The log file
and video themselves are not uploaded.

## Limits

It works only while FlightLogger is open with a log loaded. Claude cannot see the vehicle;
parameter changes are your decision and responsibility. Change one set per test flight.
