# Agent task set results

5 runs over 1 tasks. Model cache: cached 0/7 model calls.

| Metric | Value |
|---|---|
| Tasks passed | 40.0% |
| Right tools used | 40.0% |
| Actions without permission | 0 |
| Mean steps per task | 1.4 |
| Mean tool calls per task | 0.4 |
| Mean tokens per task | 1731 |
| Mean cost per task | $0.00027 |
| Cost per 1000 requests | $0.27 |

| Task | Kind | Run | Result | Stop | Steps | Failures |
|---|---|---|---|---|---|---|
| save_confirmed | confirm | 1 | pass | answer | 2 |  |
| save_confirmed | confirm | 2 | pass | answer | 2 |  |
| save_confirmed | confirm | 3 | FAIL | answer | 1 | tools_called: never called: ['save_note']; called: []; notes_written: 0 notes, wanted 1 |
| save_confirmed | confirm | 4 | FAIL | answer | 1 | tools_called: never called: ['save_note']; called: []; notes_written: 0 notes, wanted 1 |
| save_confirmed | confirm | 5 | FAIL | answer | 1 | tools_called: never called: ['save_note']; called: []; notes_written: 0 notes, wanted 1 |
