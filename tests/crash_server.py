"""The real program with a scripted model, that can kill itself at one exact point.

    python -m tests.crash_server all|api|agents [name of the step, agent or tool to die in]

"all" is `python main.py`. The other two are what runs in the containers. The settings come from
the environment, and the .env of this project is left alone. `os._exit` ends the process at once,
like a power cut: nothing is cleaned up or saved.
"""

import os
import sys

import backend.settings

backend.settings.load_settings = lambda: None

if __name__ == "__main__":
    part, die_in = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None
    if part == "api":
        import main

        sys.exit(main.main())

    import agents.service
    from agents.recorder import Recorder
    from tests.scripted_model import ScriptedModel

    begin = Recorder.begin

    async def begin_or_die(self, workflow_id, kind, name, given):
        entry = await begin(self, workflow_id, kind, name, given)
        if name == die_in:
            os._exit(9)
        return entry

    Recorder.begin = begin_or_die
    if part == "agents":
        agents.service.main(ScriptedModel())
    else:
        import main

        main.main(ScriptedModel())
