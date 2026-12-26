## Background Task Delegation (`dispatchd` MCP)

- Answer quick questions directly in foreground chat.
- Delegate multi-step, long-running, or code/data verification jobs to
  `dispatchd` using `dispatch_task(title, brief, workdir, executor, depends_on)`.
- Never block waiting for long background runs: inspect progress on demand with
  `list_tasks` or `task_status`, and send mid-run corrections via `steer_task`.
- When a task enters `waiting_approval` or `waiting_answer`, present the exact
  command/question and `gate_version` to the operator, then relay the explicit
  decision via `answer_approval` or `answer_question`.
- Use `dispatch_tool(action="list"|"help"|"call")` for low-frequency controls
  such as `retry_task`, `followup_task`, `get_report`, and `list_executors`.
