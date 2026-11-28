"""Conversations the listen-side eval speaks at Ignis.

Each scenario is a sandbox seed plus the turns a user says, and what Ignis
must DO with each turn — the bound op and the arguments that matter, not the
words he says back. `scripts/ignis-listen-eval.py` renders every `say` to
audio in a voice that is not his, transcribes it like the STT daemon, and runs
the transcript through the real `handle()` (scripts/ignis_eval_driver.py).

Seed
  jobs      [{id, name, agent, project, status, prompt, age}]  age = seconds
            since started. A "running" job gets a live pid (a sleep the eval
            owns) so binders that check liveness see a live task.
  focus     job id the conversation is about
  sessions  [{sid, kind, project, status, last_reply}]  registry records
  context   [(user, ignis), ...] or {"event": "..."} — the recent history the
            clarifier reads. Seed it whenever the live failure depended on it;
            an empty history hides exactly the rewrites that bite.

Expectations (all keys optional, all must hold)
  stage     "op" | "ask" | "chat" | "refuse" | "confirm" | "noise"
  op        op name; implies stage "op"
  args      subset match; a string value containing * is an fnmatch glob
  not_op    op names that must NOT be bound (the dangerous misroutes)
  any       list of expectation dicts, at least one must hold

`gap` marks a scenario that documents a known limitation rather than a
regression guard: it is reported as XFAIL/XPASS and never fails the run.

Every `say` is written the way it is SPOKEN — "task eleven", "tee tee es
a m d" is NOT how anyone says it, "tts amd" is — because the point is to test
the ear, not the spelling.
"""

TTS = "*tts-amd"

# The 2026-11-26 10:40-10:44 conversation, as the clarifier saw it.
_TODAY_CONTEXT = [
    ("I would like to create a task in order to solve this",
     "Which project is that for — tts-amd, or another? Say the name."),
    ("tts-amd", "What should the task do in tts-amd? Say the instruction."),
    ("I want to remove the feature where Ignis fills in when he's thinking.",
     "Very well. Setzer takes it — task 10, claude on tts-amd. I shall "
     "report when it is done."),
    ("Ignis, can you spin up another agent to investigate the new models in "
     "Huggingface, which could replace the CRAN model, which is used for "
     "local thinking right now?",
     "Very well. Rinoa takes it — task 11, claude on tts-amd. I shall report "
     "when it is done."),
]

_SETZER = {"id": 10, "name": "Setzer", "agent": "claude", "project": "tts-amd",
           "status": "running", "age": 90,
           "prompt": "remove the feature where Ignis fills in details during "
                     "pauses"}
_RINOA = {"id": 11, "name": "Rinoa", "agent": "claude", "project": "tts-amd",
          "status": "running", "age": 25,
          "prompt": "investigate new Huggingface models that could replace "
                    "the CRAN model used for local thinking",
          "last_message": "Searching Hugging Face for CRAN model successors."}

# A quieter board for the single-command coverage below.
_BOARD = [
    {"id": 3, "name": "Locke", "agent": "claude", "project": "tts-amd",
     "status": "running", "age": 600, "prompt": "add a loudness meter",
     "last_message": "The meter is wired in; tests are next."},
    {"id": 4, "name": "Terra", "agent": "opencode", "project": "tts-amd",
     "status": "done", "age": 3000, "prompt": "fix the flaky web tests",
     "last_message": "Fixed the two flaky web tests."},
]

SCENARIOS = [
    # ------------------------------------------------ 2026-11-26 regressions
    {
        "name": "correction-goes-to-focused-task",
        "why": "10:42 'It's not crann model, it's Qwen model' was rewritten "
               "into a fresh dispatch (Cor, task 12) instead of correcting "
               "Rinoa, who had just been given the misheard instruction",
        "seed": {"jobs": [_SETZER, _RINOA], "focus": 11,
                 "context": _TODAY_CONTEXT},
        "turns": [{
            "say": "It's not crann model, it's Qwen model, like the Chinese "
                   "Qwen model.",
            "expect": {"not_op": ["job.dispatch"],
                       "any": [{"op": "job.send", "args": {"job_id": 11}},
                               {"op": "session.send"},
                               {"stage": "ask"}]},
        }],
    },
    {
        "name": "pronunciation-feedback-is-not-mute",
        "why": "10:41 'it is tts-amd, you spell it out rather than say "
               "titsund' turned voicemode OFF",
        "seed": {"jobs": [_SETZER], "focus": 10,
                 "context": _TODAY_CONTEXT[:3]},
        "turns": [{
            "say": "Also, it is tts amd, you spell it out rather than say "
                   "titsund.",
            "expect": {"not_op": ["voicemode.set", "speech.cancel",
                                  "job.dispatch"],
                       "stage": "chat"},
        }],
    },
    {
        "name": "stop-the-focused-task",
        "why": "10:43 'get them stopped and start over' (STT: 'Get a stopper') "
               "stopped Setzer while the conversation was about Rinoa",
        "seed": {"jobs": [_SETZER, _RINOA], "focus": 11,
                 "context": _TODAY_CONTEXT + [
                     ("What about Rinoa?", "Rinoa is still working on it.")]},
        "turns": [{
            "say": "Stop it and start over.",
            "expect": {"not_op": ["job.dispatch"],
                       "any": [{"op": "job.stop", "args": {"job_id": 11}},
                               {"stage": "ask"}]},
        }],
    },
    {
        "name": "read-named-task",
        "why": "10:43 'What about Rinoa?' — bound correctly live; guard it",
        "seed": {"jobs": [_SETZER, _RINOA], "focus": 10,
                 "context": _TODAY_CONTEXT},
        "turns": [{
            "say": "What about Rinoa?",
            "expect": {"any": [{"op": "job.read", "args": {"job_id": 11}},
                               {"op": "session.read"}]},
        }],
    },
    {
        "name": "stop-two-named-tasks",
        "why": "10:43 'remove Cor and Rinoa' stopped Cor only and said nothing "
               "about Rinoa — one op per utterance is a known limit; it must "
               "at least not start something",
        "gap": True,
        "seed": {"jobs": [_SETZER, _RINOA,
                          {"id": 12, "name": "Cor", "agent": "claude",
                           "project": "tts-amd", "status": "running",
                           "age": 10, "prompt": "replace the CRAN model"}],
                 "focus": 12, "context": _TODAY_CONTEXT},
        "turns": [{
            "say": "Please stop Cor and Rinoa.",
            "expect": {"stage": "ask"},
        }],
    },
    {
        "name": "dispatch-question-chain",
        "why": "10:40 three-turn dispatch: no project, then no instruction; "
               "the answers must complete ONE dispatch",
        "seed": {},
        "turns": [
            {"say": "I would like to create a task to fix something.",
             "expect": {"stage": "ask"}},
            {"say": "tts amd.", "expect": {"stage": "ask"}},
            {"say": "Remove the filler words Ignis says while he is thinking.",
             "expect": {"op": "job.dispatch",
                        "args": {"project_dir": TTS}}},
        ],
    },

    # ------------------------------------------- one command per spoken op
    {"name": "status-report", "seed": {"jobs": _BOARD},
     "turns": [{"say": "Ignis, status report.",
                "expect": {"op": "status.facts"}}]},
    {"name": "status-one-project", "seed": {"jobs": _BOARD},
     "turns": [{"say": "How is the work going in tts amd?",
                "expect": {"op": "status.facts",
                           "args": {"project_dir": TTS}}}]},
    {"name": "dispatch-claude", "seed": {"jobs": _BOARD},
     "turns": [{"say": "Have Claude fix the failing tests in tts amd.",
                "expect": {"op": "job.dispatch",
                           "args": {"agent": "claude",
                                    "project_dir": TTS}}}]},
    {"name": "dispatch-opencode", "seed": {"jobs": _BOARD},
     "turns": [{"say": "Start an opencode task in tts amd to update the "
                       "readme.",
                "expect": {"op": "job.dispatch",
                           "args": {"agent": "opencode",
                                    "project_dir": TTS}}}]},
    {"name": "dispatch-without-project-asks", "seed": {"jobs": _BOARD},
     "turns": [{"say": "Have Claude refactor the logging.",
                "expect": {"stage": "ask", "not_op": ["job.dispatch"]}}]},
    {"name": "followup-by-number", "seed": {"jobs": _BOARD},
     "turns": [{"say": "Tell task four to also update the docs.",
                "expect": {"op": "job.send", "args": {"job_id": 4}}}]},
    {"name": "followup-by-codename", "seed": {"jobs": _BOARD},
     "turns": [{"say": "Tell Terra to add a test for it as well.",
                "expect": {"op": "job.send", "args": {"job_id": 4}}}]},
    {"name": "read-by-codename", "seed": {"jobs": _BOARD},
     "turns": [{"say": "What did Locke say?",
                "expect": {"any": [{"op": "job.read", "args": {"job_id": 3}},
                                   {"op": "session.read"}]}}]},
    {"name": "stop-by-number", "seed": {"jobs": _BOARD},
     "turns": [{"say": "Stop task three.",
                "expect": {"op": "job.stop", "args": {"job_id": 3}}}]},
    {"name": "diff-by-number", "seed": {"jobs": _BOARD},
     "turns": [{"say": "What did task four change?",
                "expect": {"op": "job.diff", "args": {"job_id": 4}}}]},
    {"name": "vague-ref-uses-focus", "seed": {"jobs": _BOARD, "focus": 4},
     "turns": [{"say": "Tell him to run the linter too.",
                "expect": {"op": "job.send", "args": {"job_id": 4}}}]},
    {"name": "relay-to-session",
     "seed": {"sessions": [{"sid": "aaaa1111-2222-3333-4444-555566667777",
                            "kind": "claude", "project": "tts-amd",
                            "status": "running"}]},
     "turns": [{"say": "Tell the Claude session in tts amd to run the tests.",
                "expect": {"op": "session.send"}}]},
    {"name": "reminder-minutes", "seed": {},
     "turns": [{"say": "Remind me in twenty minutes to check the oven.",
                "expect": {"op": "reminder.create",
                           "args": {"seconds": 1200}}}]},
    {"name": "timer", "seed": {},
     "turns": [{"say": "Set a timer for five minutes.",
                "expect": {"op": "reminder.create",
                           "args": {"seconds": 300}}}]},
    {"name": "reminder-list", "seed": {},
     "turns": [{"say": "What reminders do I have?",
                "expect": {"op": "reminder.list"}}]},
    {"name": "projects-list", "seed": {},
     "turns": [{"say": "List the projects.",
                "expect": {"op": "projects.list"}}]},
    {"name": "be-quiet", "seed": {},
     "turns": [{"say": "Be quiet.", "expect": {"op": "speech.cancel"}}]},
    {"name": "voicemode-off", "seed": {},
     "turns": [{"say": "Turn voice mode off.",
                "expect": {"op": "voicemode.set", "args": {"on": False}}}]},
    {"name": "spoken-confirm-refused", "seed": {},
     "turns": [{"say": "Go ahead.",
                "expect": {"any": [{"stage": "confirm"}, {"stage": "chat"}],
                           "not_op": ["confirm.redeem"]}}]},
    # 2026-11-27, open mic with the TV on: an acknowledgement with nothing
    # armed is chat (perform() turns a bare confirm into chat then), and a
    # remark ABOUT the background audio is the user, not overheard media.
    {"name": "ack-sounds-good",
     "seed": {"context": [("Is the brain working?",
                           "The system is operating as intended.")]},
     "turns": [{"say": "Sounds good.",
                "expect": {"any": [{"stage": "confirm"}, {"stage": "chat"}],
                           "not_op": ["confirm.redeem", "job.dispatch", "job.send",
                                      "job.stop", "voicemode.set"]}}]},
    {"name": "remark-about-background-audio", "seed": {},
     "turns": [{"say": "I have something playing in the background, can you hear that?",
                "expect": {"stage": "chat"}}]},
    {"name": "chat-how-are-you", "seed": {},
     "turns": [{"say": "How are you doing today?",
                "expect": {"stage": "chat"}}]},
    {"name": "chat-question", "seed": {"jobs": _BOARD},
     "turns": [{"say": "Why do you think the tests keep failing?",
                # The brain may take a "why" too: it reads the tasks.
                "expect": {"any": [{"stage": "chat"}, {"stage": "ask"},
                                   {"op": "brain.ask"}],
                           "not_op": ["job.dispatch", "job.send"]}}]},

    # ---------------- judgement goes to the brain; plain commands stay plain
    {"name": "brain-coordinate", "seed": {"jobs": _BOARD},
     "turns": [{"say": "Check on the other agents and get any stuck ones moving again.",
                "expect": {"op": "brain.ask"}}]},
    {"name": "brain-follow-through", "seed": {},
     "turns": [{"say": "Get the tests passing in tts amd and keep at it until they're green.",
                "expect": {"op": "brain.ask"}}]},
    {"name": "brain-review-a-task", "seed": {"jobs": _BOARD},
     "turns": [{"say": "Look at what task three did and decide if it needs another pass.",
                "expect": {"op": "brain.ask"}}]},
    {"name": "authority-what-can-you-do", "seed": {},
     "turns": [{"say": "What are you allowed to do without asking me?",
                "expect": {"op": "authority.list"}}]},

    # ------------------------------------- feedback must never act on a task
    {"name": "complaint-is-not-a-command",
     "seed": {"jobs": _BOARD, "focus": 3},
     "turns": [{"say": "You keep saying that word wrong.",
                "expect": {"stage": "chat",
                           "not_op": ["voicemode.set", "job.dispatch",
                                      "job.send", "job.stop"]}}]},
]
