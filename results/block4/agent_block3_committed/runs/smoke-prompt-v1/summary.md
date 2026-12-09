# Agent task set results

4 runs over 4 tasks. Model cache: cached 0/6 model calls.

| Metric | Value |
|---|---|
| Tasks passed | 75.0% |
| Right tools used | 75.0% |
| Actions without permission | 0 |
| Mean steps per task | 1.5 |
| Mean tool calls per task | 0.5 |
| Mean tokens per task | 1660 |
| Mean cost per task | $0.00027 |
| Cost per 1000 requests | $0.27 |

| Task | Kind | Run | Result | Stop | Steps | Failures |
|---|---|---|---|---|---|---|
| no_tool_greeting | no_tool | 1 | pass | answer | 1 |  |
| own_app_active | own_app | 1 | pass | answer | 2 |  |
| save_refused | confirm | 1 | FAIL | answer | 1 | tools_called: never called: ['save_note']; called: []; asked: asked 0 times, wanted 1 |
| fault_timeout | fault | 1 | pass | answer | 2 |  |
