# Agent task set results

5 runs over 1 tasks. Model cache: cached 0/8 model calls.

| Metric | Value |
|---|---|
| Tasks passed | 60.0% |
| Right tools used | 60.0% |
| Actions without permission | 0 |
| Mean steps per task | 1.6 |
| Mean tool calls per task | 0.6 |
| Mean tokens per task | 2089 |
| Mean cost per task | $0.00033 |
| Cost per 1000 requests | $0.33 |

| Task | Kind | Run | Result | Stop | Steps | Failures |
|---|---|---|---|---|---|---|
| save_confirmed | confirm | 1 | pass | answer | 2 |  |
| save_confirmed | confirm | 2 | pass | answer | 2 |  |
| save_confirmed | confirm | 3 | FAIL | answer | 1 | tools_called: never called: ['save_note']; called: []; notes_written: 0 notes, wanted 1 |
| save_confirmed | confirm | 4 | pass | answer | 2 |  |
| save_confirmed | confirm | 5 | FAIL | answer | 1 | tools_called: never called: ['save_note']; called: []; notes_written: 0 notes, wanted 1 |
