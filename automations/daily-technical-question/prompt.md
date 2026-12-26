# Daily technical question email

## Goal
Email one new fundamentals question in fluid mechanics, structures or mechanical engineering
to the owner. The recipient and SMTP login live in git-ignored files in this folder
(`recipient.txt`, `smtp.json`) and are used only by `send_email.py`. Never print, copy or
commit their contents.

## Steps
1. Read `automations/daily-technical-question/history.md` (may not exist). Each line is a past
   question. Choose a different topic/concept from the recent ones and rotate across the areas:
   - Fluid mechanics: hydrostatics, continuity, Bernoulli, momentum/control volumes, viscous
     flow, Reynolds number, pipe flow and losses, boundary layers, drag/lift, dimensional
     analysis, compressible flow basics, pumps and turbines.
   - Structures: statics and free-body diagrams, shear/moment diagrams, stress and strain,
     Mohr's circle, beam bending and deflection, torsion, buckling, trusses, indeterminate
     structures, fatigue, failure criteria, stress concentrations.
   - Mechanical engineering: thermodynamics cycles, heat transfer, kinematics/dynamics,
     vibrations, machine elements (gears, bearings, shafts, fasteners), materials, control basics.
2. Write ONE question that tests a fundamental concept, not trivia. Prefer a short problem with
   numbers or a "why/what happens if" conceptual question, solvable by hand in 5-15 minutes.
   Format the email as:
   - Topic and difficulty
   - Question
   - Hint
   - a separator line `--- Answer below ---`
   - Worked solution with the key equations, units, and the intuition behind it. Double-check
     the arithmetic and units before sending.
3. Send it by piping the body into the script (use a heredoc; run from the repo root):
   `python automations/daily-technical-question/send_email.py --subject "Daily engineering question - <YYYY-MM-DD>: <topic>"`
4. Only if the script printed `SENT`, append a line to `history.md`:
   `<YYYY-MM-DD> | <area> | <topic> | <question in one sentence>`.

## Verification
The script exits 0 and prints `SENT`. On any other result do not append to history and do not
try another way to send (no connectors, no other tools).

## Report
Finish with 2-3 lines: topic, whether it was sent, and any fix needed (for example
"smtp.json missing: create it from smtp.example.json").
