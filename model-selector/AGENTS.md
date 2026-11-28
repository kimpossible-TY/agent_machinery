# Model Selector

Read /Users/taeyoung/Developer/agent_skills/GLOBAL.md for shared development guidance.

This program recommends execution profiles. PM owns task execution and DAG scheduling.
Do not build another orchestration service. Provider calls require explicit `--live`.
Never put credentials into fixtures, logs or commits. Fixture outputs must remain labeled.
Use Python standard library for the core and REST adapter. Preserve task identity on resume.
Run `PYTHONPATH=src python3 -m unittest discover -s tests -v` before reporting changes.
