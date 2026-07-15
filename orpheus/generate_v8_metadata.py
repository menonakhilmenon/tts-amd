#!/usr/bin/env python3
"""Build the v8 training sentence set.

v8 targets the two observed failure modes of v7_2 in daily use:
  1. word mangling — fixed by training only on ASR-verified clips of the
     vocabulary Ignis actually speaks (real agentspeak.log lines, task
     codenames, controller phrasing, technical terms)
  2. long repetition loops — stressed with long sentences at generation
     time so loopy behaviour is produced, caught by the filter, and only
     clean long-form clips make it into training

Output: orpheus/training_data_v8/sentences.csv  (columns: id,text)
"""
import csv
import os
import random
import re

random.seed(8)

BASE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(BASE)
OUT_DIR = os.path.join(BASE, "training_data_v8")
OUT_CSV = os.path.join(OUT_DIR, "sentences.csv")
SPEAK_LOG = os.path.join(REPO, ".voice", "agentspeak.log")

FF_NAMES = [
    "Noctis", "Gladiolus", "Prompto", "Lunafreya", "Aranea", "Cor", "Iris",
    "Tifa", "Aerith", "Barret", "Yuffie", "Vincent", "Squall", "Rinoa",
    "Quistis", "Zell", "Tidus", "Yuna", "Auron", "Wakka", "Lulu", "Rikku",
    "Terra", "Locke", "Celes", "Edgar", "Sabin", "Setzer", "Vivi", "Zidane",
    "Garnet", "Steiner", "Freya", "Balthier", "Fran", "Ashe", "Vaan",
    "Penelo", "Lightning", "Vanille", "Sazh", "Fang", "Hope", "Cecil",
    "Kain", "Rydia", "Bartz", "Faris", "Galuf",
]

EMOTION_TAGS = ["<laugh>", "<chuckle>", "<sigh>", "<gasp>", "<groan>",
                "<yawn>", "<cough>", "<sniffle>"]


def real_usage_lines(limit=150):
    """Lines Ignis has actually spoken, from the agentspeak log."""
    lines = []
    seen = set()
    if not os.path.isfile(SPEAK_LOG):
        return lines
    pat = re.compile(r"^\[[^\]]+\] \([^)]*\) (.+)$")
    for raw in open(SPEAK_LOG, encoding="utf-8", errors="replace"):
        m = pat.match(raw.strip())
        if not m:
            continue
        text = m.group(1).strip()
        # sane spoken sentences only
        if not (20 <= len(text) <= 220):
            continue
        if len(text.split()) < 4:
            continue
        if "ignis" in text.lower():          # never train name leakage
            continue
        if any(c in text for c in "{}[]|`"):
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        lines.append(text)
    random.shuffle(lines)
    return lines[:limit]


def codename_lines():
    """Every codename in a natural controller sentence — these words must
    be pronounced correctly every day."""
    frames = [
        "{n} has finished the task in the repository.",
        "{n} takes it. I shall report when it is done.",
        "Passing that along to {n} now.",
        "{n} is still at work on the tests.",
        "Consider it done — {n} handled the refactor admirably.",
        "Very well, {n} shall hear of it.",
        "I am afraid {n} has run into trouble with the build.",
    ]
    out = []
    for i, n in enumerate(FF_NAMES):
        out.append(frames[i % len(frames)].format(n=n))
    return out


def technical_lines():
    return [
        "The T.T.S. pipeline is running locally on the graphics card.",
        "Claude has committed the changes and pushed them to the repository.",
        "Opencode reports the tests are passing on the main branch.",
        "The A.P.I. call timed out, so I fell back to the local model.",
        "Whisper transcribed your words in just under two seconds.",
        "The container restarted cleanly and the daemon is listening.",
        "The commit is on the main branch; the working tree is clean.",
        "Two agents are working in parallel on separate branches.",
        "The validation suite passed nineteen of nineteen checks.",
        "The microphone wedged again; a replug will sort it out.",
        "The rebase completed without conflicts, mercifully.",
        "The G.P.U. is handling both synthesis and the summariser.",
        "The kernel module loaded, though the firmware grumbled about it.",
        "The pull request awaits your review whenever you are ready.",
        "Latency is down to two and a half seconds on the cloud path.",
        "The session resumed exactly where it left off.",
        "The registry shows three idle sessions and one awaiting input.",
        "The hotkey types your words into whichever window has focus.",
        "The speech queue jammed earlier; I have since repaired it.",
        "The build failed twice before succeeding on the third attempt.",
        "The daemon holds the socket open and answers in milliseconds.",
        "Your branch is eight commits ahead of origin main.",
        "The config file lives under your home directory, as expected.",
        "The lock releases automatically when the utterance completes.",
        "The clarifier repaired the transcript before routing it.",
        "The task finished in ninety seconds, well within budget.",
        "The summary came from the local model; the cloud stayed idle.",
        "The agents are muted while voicemode remains off.",
        "The transcript matched at ninety percent word overlap.",
        "The fallback fired because the primary path timed out.",
        "Both integrations speak through the same audio pipeline.",
        "The benchmark puts first audio at six hundred milliseconds.",
        "The quantised model loads in roughly four seconds.",
        "The scheduler dispatched the job to the idle worker.",
        "The permission gate requires your spoken confirmation.",
        "The status report covers every agent on this machine.",
        "The audio device reconnected after the speaker woke up.",
        "The index rebuilt itself overnight without incident.",
        "The retry succeeded where the first two attempts failed.",
        "The log shows nothing amiss since the last restart.",
    ]


def status_report_lines():
    out = []
    frames = [
        "Task {a} finished {m} minutes ago; task {b} is still running.",
        "{n} concluded successfully after {m} minutes of work.",
        "Two tasks are running, and a third awaits your confirmation.",
        "{n} finished the job on the blog project {m} minutes prior.",
        "All is quiet. No tasks running, nothing awaiting your attention.",
        "A claude session in the voice project replied {m} minutes ago.",
        "{n} reports the tests now pass; {p} is still investigating.",
    ]
    names = random.sample(FF_NAMES, 14)
    for i in range(14):
        out.append(frames[i % len(frames)].format(
            a=random.randint(1, 9), b=random.randint(10, 19),
            m=random.randint(2, 50), n=names[i],
            p=names[(i + 7) % 14]))
    return out


def long_lines():
    """Loop stressors: long, clause-heavy sentences."""
    return [
        "Should the build falter once more, I would suggest we pause, take stock of the dependencies, and only then attempt the migration again with a clearer head.",
        "The report is ready, the tests are green, the branch is pushed, and all that remains is for you to glance over the diff whenever you find a spare moment.",
        "While you were away, three tasks completed, one stalled on a permission prompt, and the microphone, true to form, required yet another replug before it would listen.",
        "If we route the summary through the local model first and reserve the cloud for the difficult cases, we keep both the latency and the bill agreeably small.",
        "The refactor touched fourteen files across the authentication module, yet every existing test still passes, which speaks rather well of the original design.",
        "Before we deploy, do confirm the configuration one final time: the ports, the model paths, the fallback order, and of course the permission gates.",
        "One task is drafting the release notes, another is combing the logs for that elusive race condition, and a third simply waits for your word to proceed.",
        "It would be prudent, I think, to commit what we have, push it upstream, and let the overnight validation tell us whether the optimism was warranted.",
        "The transcription arrived swiftly, the router chose correctly, the agent answered at length, and the summary reached your ears in under twenty seconds altogether.",
        "Given the hour, might I suggest we let the agents finish their work, review the results over breakfast, and postpone any further heroics until morning.",
        "The pipeline now checks the audio for silence, verifies the transcript against your words, and refuses to type anything it cannot vouch for.",
        "Every stage of the voice pathway is validated nightly: the microphone, the transcription, the routing, the synthesis, and the speakers themselves.",
        "He spent the better part of an hour chasing the bug, only to discover the configuration file had been pointing at the wrong socket all along.",
        "The upgrade went smoothly on the whole, though the container needed rebuilding and the cache, as ever, demanded to be cleared twice.",
        "Once the dataset is filtered, assembled, and tokenised, the training itself takes scarcely half an hour on the processor alone.",
        "Do remind me, when the quarterly review arrives, that the audio pipeline deserves a proper regression suite of its own.",
        "The agents worked through the night, and by morning the queue was empty, the logs were tidy, and nothing whatsoever was on fire.",
        "I have taken the liberty of summarising the findings, flagging the two riskiest changes, and drafting a rollback plan, just in case.",
        "The first attempt looped, the second cut out early, but the third, with the guard in place, came through clean from start to finish.",
        "If the cloud is unreachable, the words pass through untouched, which is far better than leaving you talking to dead air.",
        "The new model pronounces the difficult names correctly, keeps its composure on long sentences, and no longer wanders off mid-thought.",
        "Between the dictation hotkey and the controller hotkey, there is rather little one cannot accomplish without touching the keyboard.",
        "The session registry remembers every agent on the machine, what it last said, and whether it still waits on your input.",
        "A gentle reminder that the elevated task from earlier still awaits your confirmation, and will lapse quietly in another minute.",
        "The benchmark suggests the quantised model loses almost nothing in clarity while gaining a threefold improvement in speed.",
        "When the microphone wedges, the notification tells you plainly, rather than letting you dictate into the void as before.",
        "The summary is deliberately brief: what changed, what broke, and what requires a decision from you before we continue.",
        "Should you wish to silence the lot of us, a single spoken word suffices, and voicemode will hold until you say otherwise.",
        "The loop guard watches the token stream, and the moment the model begins repeating itself, the utterance is cut short cleanly.",
        "It is a small thing, perhaps, but the acknowledgment arriving within three seconds makes the whole exchange feel rather more alive.",
    ]


def emotion_lines():
    base = [
        "That is a rather amusing turn of events, I must say.",
        "Perhaps we should reconsider the entire approach.",
        "What on earth has happened to the build this time?",
        "This meeting could scarcely be any longer.",
        "The tests failed again, for the fourth time today.",
        "At last, the deployment has gone through cleanly.",
        "The dust in this server room is quite something.",
        "Well, that was an unexpectedly graceful recovery.",
        "I did warn you the cache would betray us eventually.",
        "Another merge conflict. How delightful.",
        "The demo went beautifully, against all odds.",
        "It appears we have been debugging the wrong file entirely.",
        "The long night of refactoring is finally behind us.",
        "Mind the coffee — the keyboard has suffered enough.",
        "Victory, at last, over the flakiest test in the suite.",
        "One more incident like that and I shall need a holiday.",
    ]
    out = []
    for i, s in enumerate(base):
        tag = EMOTION_TAGS[i % len(EMOTION_TAGS)]
        pos = i % 3
        if pos == 0:
            out.append(f"{tag} {s}")
        elif pos == 1:
            words = s.split()
            mid = len(words) // 2
            out.append(" ".join(words[:mid]) + f" {tag} " + " ".join(words[mid:]))
        else:
            out.append(f"{s} {tag}")
    return out


def plain_short_lines():
    return [
        "Very well, on it.",
        "One moment, if you please.",
        "Consider it done.",
        "Right away.",
        "The task is underway.",
        "Nothing requires your attention at present.",
        "I shall report when it is done.",
        "As you wish.",
        "That went rather well.",
        "Understood. Proceeding now.",
        "Gathering the full picture now.",
        "Say the word and I shall stop it.",
        "All agents are accounted for.",
        "Your instruction has been passed along.",
        "The recording has begun.",
        "Dictation is ready when you are.",
    ]


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    sections = [
        ("real", real_usage_lines()),
        ("codename", codename_lines()),
        ("technical", technical_lines()),
        ("status", status_report_lines()),
        ("long", long_lines()),
        ("emotion", emotion_lines()),
        ("plain", plain_short_lines()),
    ]
    rows = []
    seen = set()
    for section, lines in sections:
        for text in lines:
            key = text.lower().strip()
            if key in seen:
                continue
            seen.add(key)
            rows.append({"id": f"{section}_{len(rows):04d}", "text": text})

    with open(OUT_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["id", "text"])
        w.writeheader()
        w.writerows(rows)

    print(f"Wrote {len(rows)} sentences to {OUT_CSV}")
    for section, lines in sections:
        print(f"  {section:10s} {len(lines)}")


if __name__ == "__main__":
    main()
