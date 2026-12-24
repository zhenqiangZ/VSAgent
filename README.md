<div align="center">

<img src="assets/banner.svg" alt="VSAgent — From Molecule Ranking to Scientific Discovery" width="100%">

**An Agentic Framework for Hypothesis-Orchestrated Virtual Screening**

[简体中文](README_CN.md) · [Architecture](#system-architecture) · [Quick Start](#quick-start) · [Documentation](#documentation)

</div>

> **Status:** Research software under active development. The available workflow depends on the configured model provider, installed optional dependencies, external scientific programs and input data. Computational predictions are not experimental validation.

## Overview

Virtual screening is often implemented as a fixed sequence: prepare a target, choose a ligand library, run docking or scoring, rank candidates and select compounds for testing. This can automate calculations, but it leaves a central research question largely to the investigator:

**Given the evidence available now, which screening strategy should be tried next—and what would make that strategy worth testing?**

VSAgent is designed to organize virtual screening as an adaptive scientific investigation. It coordinates specialized agent roles and domain tools, maintains traceable computational artifacts, evaluates evidence and supports the formulation of testable hypotheses. The choice of **library, method and execution order** is treated as part of the research problem rather than assumed to be fixed in advance.

The aim is not only to rank molecules, but to make the reasoning behind screening decisions inspectable: what information was used, which computations support a conclusion, where uncertainty remains and what should be examined next.

## Why VSAgent?

| Fixed screening workflow | VSAgent design direction |
|---|---|
| Uses a largely predefined sequence of methods | Selects and revises task sequences in response to the research question and available evidence |
| Treats scores and rankings as the main output | Connects results to input quality, execution validity, provenance and uncertainty |
| Often compares candidate scores without enough protocol context | Makes comparability and shared assumptions explicit when comparing computations |
| Leaves mechanistic interpretation and experiment planning largely separate | Connects interaction analysis to testable binding-mode and SAR hypotheses |
| Produces files that can be difficult to trace across steps | Maintains research artifacts and links between upstream inputs and downstream results |

These are design principles, not a claim of demonstrated superiority over all conventional virtual-screening systems. Comparative discovery performance requires controlled benchmarks and experimental validation.

## Scientific workflow

<p align="center">
  <img src="assets/scientific-workflow.svg" alt="VSAgent hypothesis-driven scientific workflow" width="96%">
</p>

1. **Define the question.** Specify the target, research objective, available information and practical constraints.
2. **Investigate the target.** Examine structures, binding pockets and ligand information relevant to the question.
3. **Choose a screening strategy.** Select the next library, method and task sequence based on the current information state.
4. **Execute and evaluate.** Coordinate preparation, screening, affinity-related and candidate-analysis tasks where the required tools are available.
5. **Integrate evidence.** Track input, execution, result and conclusion quality; preserve provenance and identify uncertainty.
6. **Formulate a testable hypothesis.** Connect a proposed binding feature or SAR relationship to supporting evidence, a discriminating experiment and falsification criteria.
7. **Refine the next step.** Use new computational results—and experimental measurements supplied by the researcher—to update the investigation.

VSAgent orchestrates computational work. Wet-lab experiments are performed externally; their measurements must be supplied to the project before they can inform subsequent reasoning.

## Current capabilities

- **Multi-agent task orchestration:** A principal agent coordinates the documented specialist roles, task hand-offs and review of returned results. See [the ten-role design](docs/ten-agent-design.md).
- **Research workflow:** The project organizes work around structure discovery, pocket analysis, ligand analysis, screening, evaluation, affinity training and affinity scoring.
- **Structure and molecular workflows:** Supported tasks include structure and pocket investigation, molecular preparation, docking and pose/candidate analysis, subject to the installed toolchain.
- **Autonomous input preparation:** The `prepare` role can use workspace commands and project Python APIs to adapt structures, ligands and datasets to downstream requirements, validate outputs and register formal products with `register_product`, without a fixed preparation sequence.
- **Affinity modelling:** Affinity training and scoring run in the main environment against the VCrossFormer files in `models/DTA`. Their applicability is target- and pocket-dependent.
- **Interaction and cross-computation analysis:** Molecular interaction patterns and outputs from different computations can be inspected in context rather than treated as interchangeable scores.
- **Local research retrieval:** The project can use user-provided files and a local corpus; semantic retrieval is included after the embedding model is downloaded. Compound-library sources currently include user files and ChEMBL neighbourhood retrieval.
- **Traceable outputs:** Run outputs, metadata and project state are stored in structured locations so that intermediate results can be inspected.

The generated [tool reference](docs/tools.md) is the source of truth for the current tool inventory, arguments and limitations. It is generated from the project and should not be edited manually.

## System architecture

<p align="center">
  <img src="assets/agent-architecture.svg" alt="VSAgent agent and scientific-state architecture" width="96%">
</p>

The architecture separates three concerns:

1. **Orchestration:** interpret the research request, plan work, dispatch specialist tasks and review results.
2. **Scientific execution:** run the selected structure, ligand, screening, evaluation and affinity workflows through registered tools.
3. **Research state:** preserve artifacts, metadata, logs, evidence and provenance so that results can be checked and reused.

The detailed responsibilities and boundaries of the ten agent roles are documented in [docs/ten-agent-design.md](docs/ten-agent-design.md). The current system design is described in [docs/design.md](docs/design.md).

### Evidence and quality discipline

VSAgent's research logic distinguishes four quality layers:

- **Input quality:** are the target, structure, ligand and other inputs suitable for the task?
- **Execution quality:** did the selected method run under the intended protocol?
- **Result quality:** are the generated poses, scores or predictions technically credible?
- **Conclusion quality:** does the evidence actually support the stated interpretation?

It also matters whether uncertainty comes from the model, the input or the underlying biology. Agreement between methods is not automatically independent confirmation: methods may share structures, assumptions or training data. Scores on incompatible scales should not be averaged or treated as votes.

## Quick start

### Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Node.js and npm for the frontend assets
- AutoDock Vina and AutoGrid4 binaries for docking, on `PATH` or in `.venv/bin`
- The VCrossFormer source code and weights in `models/DTA` for affinity training and scoring
- An OpenAI-compatible model API. Enter the endpoint, API key and model name in the application.

### Install the environment

All Python capabilities (chemistry, semantic retrieval, affinity and Linux packaging) are core dependencies in `requirements.txt`:

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python --index-strategy unsafe-best-match -r requirements.txt
```

Download the embedding model once:

```bash
.venv/bin/python -m vsagent.core.embed download
.venv/bin/python -m vsagent.core.embed index
```

Build the web assets and install the browser test dependencies:

```bash
cd viz
npm install
npm run build
mkdir -p ../web/vendor && cp build/viewer/*.js ../web/vendor/
npx playwright install chromium
cd ..
```

Install `vina` and `autogrid4` into `PATH` or `.venv/bin` (for example `autodock-vina` and `autogrid` packages). Affinity uses `models/DTA` in the main environment; no separate `models/DTA/.venv` is needed. Without the model files the affinity tools return an installation instruction.

### Configure the model

Start VSAgent and enter:

```text
/model
```

Provide the API endpoint, key and model name. The connection is stored in `~/.vsagent/connection.toml` with restrictive file permissions. The application can start before this file exists, but a model connection is required before sending a task. Use `/model <name>` to change the model name without changing the endpoint or key.

### Run VSAgent

```bash
python -m vsagent
# or
python __main__.py
```

The terminal workspace supports task input, slash commands, file selection and panels for sessions, artifacts, sub-agents and usage.

The web interface is a read-only view of the same project data; it also supports submitting and organizing corpus material:

```bash
python -m vsagent.core.web
```

The default port is `8860`; set `VSA_WEB_PORT` to use another port.

## Outputs and project data

| Location | Contents |
|---|---|
| `~/.vsagent/` | Session state, model connection, registry, traces and pocket-grid cache |
| `runs/` | Run-specific outputs and `meta.json` |
| `corpus/` | Local papers and web material used for retrieval |
| `logs/` | Project-level file-read logs; session traces are under `~/.vsagent/logs/` |
| `.probe/` | Temporary scripts and test artifacts; ignored by Git |

## Testing and development

Tests are script-based; the project does not use pytest as its primary test runner.

```bash
.venv/bin/python tests/test_agent.py
.venv/bin/python tests/test_agent.py --list
.venv/bin/python tests/test_agent.py --only loop
.venv/bin/python tests/test_principal_entry.py
.venv/bin/python tests/test_principal_recovery.py
.venv/bin/python tests/test_eval_autonomy.py
.venv/bin/python tools/eval_autonomy.py --help
.venv/bin/python tools/eval_autonomy.py --output .probe/autonomy_eval/current.json
.venv/bin/python tools/check_all.py --list
.venv/bin/python tests/test_smoke.py  # known status-bar branch assertion failure; does not count as passed
```

Additional checks:

```bash
.venv/bin/python tools/check_prefix.py
.venv/bin/python tools/check_web_api.py
.venv/bin/python tools/check_retrieval.py
.venv/bin/python tools/check_demo_data.py
```

Linux packaging (PyInstaller is included in `requirements.txt`; Windows is not configured):

```bash
.venv/bin/pyinstaller --clean vsagent.spec   # default: onedir -> dist/VSAgent/VSAgent
VSA_BUILD_MODE=onefile .venv/bin/pyinstaller --clean vsagent.spec   # portable onefile
```

Default packaging excludes training-only heavy dependencies (`torch`, `dgl`, `torchdata`, `transformers`); set `VSA_PYINSTALLER_EXCLUDES=` to build with the full set.

`tests/test_smoke.py` includes the agent checks, so it is the broad smoke test after core changes.

## Documentation

| Document | Purpose |
|---|---|
| [docs/design.md](docs/design.md) | Current system design: layers, kernel, context, tools, corpus, interfaces, state and multi-agent architecture |
| [docs/tools.md](docs/tools.md) | Generated tool reference, including arguments and limitations |
| [docs/ten-agent-design.md](docs/ten-agent-design.md) | Responsibilities, deliverables and boundaries of the ten agent roles |
| [docs/history.md](docs/history.md) | Design decisions, constraints and rationale |
| [docs/review.md](docs/review.md) | Observed behaviour, measurements and failure modes |
| [docs/reference.md](docs/reference.md) | Evaluation references, external services, local paths and environment variables |
| [dist/AGENTS.md](dist/AGENTS.md) | Project rules and task-confirmation criteria for the agents |
| [dist/rules/](dist/rules/) | Global invariants, role deliverables, stage criteria and method references |
| [docs/archive/](docs/archive/) | Historical plans and process notes |

## Scientific scope and limitations

The following boundaries are important when interpreting results:

- **Docking scores are protocol-dependent.** They are comparable only within a suitably matched receptor, search box, force field and parameter setup; they are not binding free energies.
- **Affinity models are pocket-dependent.** A model trained for one target pocket should not be assumed to transfer to another receptor or pocket without retraining and evaluation.
- **Predicted structures carry additional uncertainty.** AlphaFold structures may be used when experimental structures are unavailable, but pocket interpretation should be treated with lower confidence.
- **Compound-library coverage is limited.** Current sources are user-provided files and ChEMBL neighbourhood retrieval; ZINC and Enamine are not currently integrated as built-in sources.
- **Software tests are not discovery benchmarks.** Current evaluation establishes implementation correctness and checks selected workflow behaviours. A systematic task-level success-rate benchmark and scripted baseline comparison have not yet been established.
- **Experimental validation remains external.** A computational hit or mechanistic explanation should be treated as a hypothesis until tested experimentally.

For current measured behaviour and known failure modes, see [docs/review.md](docs/review.md).

## Roadmap

The research direction is to evaluate whether evidence-aware strategy selection and hypothesis-guided follow-up improve the efficiency of hit discovery. Important next evaluations include:

- controlled task-level comparisons against fixed screening workflows and scripted baselines;
- ablations of planning, evidence-quality assessment, cross-method comparison and hypothesis generation;
- prospective experiments that test whether proposed hypotheses improve candidate selection;
- evaluation across targets, structures and ligand-library conditions.

These are research objectives, not completed performance claims.

## Citation and license

If you use VSAgent in research, cite the repository and the exact commit or release used. Add a formal paper citation when the associated manuscript and bibliographic information are public.

Check the repository's current license file and terms before redistributing or incorporating the software. This README does not imply a particular license.

---

<div align="center">

**VSAgent — Hypothesis. Evidence. Discovery.**

</div>
