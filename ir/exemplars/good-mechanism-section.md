When an automated tool shares a process with the web server, a single prompt injection can read any credential file the server can touch. Telling the model "never read secret files" fails because the rule lives inside the same context window an attacker controls.

Move the boundary to the operating system instead. Run each tool server as its own isolated service account with a read-only root filesystem and only the workspace directory mounted writable. The OS kernel enforces that rule outside the model's context, regardless of which model runs.

In the accompanying diagram, follow the request arrow from the prompt into the service unit: the read attempt stops at the kernel mount boundary before reaching host secrets.

Caveat: process isolation stops unauthorized file access on the host, not bad logic inside files the service legitimately owns.
