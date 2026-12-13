"""Question catalog and batching utilities for gemini-decision-1 (SPEC.md Section 5).

Defines all 37 templates across the 6 semantic groups (S, B, E, P, R, V):
- 2 routing templates (`S_role`, `E_role`)
- 35 scored evaluation templates (including `S_missing_visual_aid`,
  `B_unstructured_multi_check`, `B_proof_arc_coherence`,
  `B_definition_rationale`, `B_title_purity`,
  `P_unlinked_mention`, `P_missing_state_gap`, `P_repeated_tool_no_contrast`,
  `P_missing_justification`, `P_footnote_spam`, `P_transition_motivation`,
  `P_register_shorthand`, `P_missing_paragraph_break`,
  `P_spurious_paragraph_break`, and multimodal-only `V_rendered_legibility`
  instantiated on both `[S]` and `[V]` blocks in multimodal `document-check`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any

from math_agent_linter.models import (
    BlockKind,
    ParsedDocument,
    QuestionDirection,
    QuestionSpec,
    QuestionType,
)

QUESTION_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_API_QUESTIONS_PER_REQUEST = 1000
DEFAULT_BATCH_SIZE = 500

TIER1_TEMPLATE_IDS: frozenset[str] = frozenset(
    {
        "B_hypotheses_complete",
        "B_type_index_error",
        "B_unverified_candidate",
        "R_supports_claim",
    }
)

# Maps conditional templates to (router_template_id, active_router_choices).
ROUTER_CONDITIONS: dict[str, tuple[str, frozenset[str]]] = {
    "S_baseline_bottleneck": ("S_role", frozenset({"central_concept"})),
    "S_interpretation": ("S_role", frozenset({"central_concept", "major_result"})),
    "E_purpose_stated_before": (
        "E_role",
        frozenset({"nontrivial_derivation", "operator_transfer"}),
    ),
}

# Exact lightweight template subset evaluated by Sequential Reader Pass (`reader-check`).
READER_CHECK_TEMPLATE_IDS: frozenset[str] = frozenset(
    {
        "P_missing_state_gap",
        "P_repeated_tool_no_contrast",
        "E_role",
        "E_purpose_stated_before",
    }
)

# Post-result transition template evaluated on non-proof transition paragraphs in `reader-check`.
READER_TRANSITION_TEMPLATE_IDS: frozenset[str] = frozenset(
    {
        "P_transition_motivation",
    }
)


@dataclass(frozen=True)
class QuestionTemplate:
    """Reusable specification for instantiating a block-bound QuestionSpec."""

    template_id: str
    group: BlockKind
    qtype: QuestionType
    direction: QuestionDirection
    instructions_template: str
    criteria: dict[str, str] | list[str]
    is_tier1: bool = False
    multimodal_only: bool = False
    document_only: bool = False
    prescription: str = ""

    def instantiate(
        self,
        block_id: str,
        *,
        group_override: str | None = None,
    ) -> QuestionSpec:
        """Instantiate a concrete QuestionSpec bound to a specific tagged block."""
        key = make_question_key(block_id, self.template_id)
        instructions = self.instructions_template.format(block_id=block_id)
        if isinstance(self.criteria, dict):
            criteria: dict[str, str] | list[str] = {
                k: v.format(block_id=block_id) for k, v in self.criteria.items()
            }
        else:
            criteria = [item.format(block_id=block_id) for item in self.criteria]
        return QuestionSpec(
            key=key,
            block_id=block_id,
            template_id=self.template_id,
            qtype=self.qtype,
            instructions=instructions,
            criteria=criteria,
            group=group_override or self.group,
            direction=self.direction,
            is_tier1=self.is_tier1,
            multimodal_only=self.multimodal_only,
            prescription=self.prescription,
        )


def make_question_key(block_id: str, template_id: str) -> str:
    """Build and validate a Decisions API question key `{BlockID}__{TemplateID}`."""
    raw_key = f"{block_id}__{template_id}"
    sanitized = re.sub(r"[^A-Za-z0-9_-]", "_", raw_key)
    if len(sanitized) > 64:
        # Preserve template suffix so the key remains informative and bounded.
        max_prefix = 64 - len(template_id) - 2
        if max_prefix < 1:
            sanitized = sanitized[:64]
        else:
            sanitized = f"{block_id[:max_prefix]}__{template_id}"
            sanitized = re.sub(r"[^A-Za-z0-9_-]", "_", sanitized)[:64]
    if not QUESTION_KEY_PATTERN.fullmatch(sanitized):
        raise ValueError(f"Invalid Decisions API question key: {sanitized!r}")
    return sanitized


QUESTION_TEMPLATES: tuple[QuestionTemplate, ...] = (
    # ------------------------------------------------------------------
    # Group 1: Subsection [S_i] — Narrative arc, tail collapse, visual aid
    # ------------------------------------------------------------------
    QuestionTemplate(
        template_id="S_role",
        group="S",
        qtype="choice",
        direction="router",
        instructions_template=(
            "Classify the mathematical role of subsection [{block_id}] in the exposition."
        ),
        criteria={
            "central_concept": (
                "Introduces a major new mathematical concept, function space, "
                "operator, or structural construction that serves as a core "
                "object of the section."
            ),
            "major_result": (
                "Derives or proves a principal theorem, proposition, representation "
                "formula, or structural property using established objects."
            ),
            "routine_support": (
                "Provides a brief chapter/section opening preview, notation "
                "setup, short auxiliary lemma, routine calculation, review, or "
                "transitional remark."
            ),
        },
    ),
    QuestionTemplate(
        template_id="S_baseline_bottleneck",
        group="S",
        qtype="noul",
        direction="requirement",
        instructions_template=(
            "In subsection [{block_id}], does the exposition begin with a familiar "
            "baseline case or motivating question and identify a concrete "
            "mathematical bottleneck before introducing the new definition or "
            "construction?"
        ),
        criteria={
            "true_description": (
                "Before stating the new definition or construction, subsection "
                "[{block_id}] grounds the discussion in a familiar case, example, "
                "or prior problem and identifies the mathematical limitation or "
                "question that makes the new object necessary."
            ),
            "false_description": (
                "Subsection [{block_id}] drops the new definition or construction "
                "cold at the start, or offers only a bare one-sentence announcement "
                "skipping any baseline case or mathematical motivation."
            ),
        },
        prescription=(
            "Before introducing the new definition or construction, briefly recall "
            "a familiar baseline case and state the exact mathematical bottleneck "
            "that motivates each ingredient."
        ),
    ),
    QuestionTemplate(
        template_id="S_fake_dilemma",
        group="S",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In subsection [{block_id}], does the exposition fabricate an artificial "
            "dilemma or a mathematically unnecessary failed approach purely for "
            "narrative effect?"
        ),
        criteria={
            "true_description": (
                "Subsection [{block_id}] invents a contrived obstacle, strawman "
                "failure, or forced necessity claim that adds theatrical drama "
                "rather than genuine mathematical insight."
            ),
            "false_description": (
                "Any motivation or obstacle discussed in subsection [{block_id}] "
                "reflects genuine mathematical structure, or the subsection "
                "proceeds directly from its local purpose."
            ),
        },
        prescription=(
            "Remove the contrived failure narrative or artificial dilemma and "
            "motivate the construction directly from the real mathematical purpose."
        ),
    ),
    QuestionTemplate(
        template_id="S_interpretation",
        group="S",
        qtype="noul",
        direction="requirement",
        instructions_template=(
            "In subsection [{block_id}], does the exposition explain the geometric, "
            "physical, analytic, or structural significance of its main result or "
            "construction (either after the derivation, woven into the argument, "
            "or as a conceptual bridge to what follows)?"
        ),
        criteria={
            "true_description": (
                "Subsection [{block_id}] makes clear what its main result or "
                "construction means geometrically, physically, analytically, or "
                "structurally—whether in a closing remark, woven through the "
                "derivation, or by setting up the next subsection's problem."
            ),
            "false_description": (
                "Subsection [{block_id}] states and proves a major standalone "
                "theorem or formula in dry formal isolation and stops abruptly "
                "with zero explanation of what the result means or why it matters."
            ),
        },
        prescription=(
            "Add a brief closing interpretation explaining the geometric, physical, "
            "or analytic meaning of the result and how it feeds forward."
        ),
    ),
    QuestionTemplate(
        template_id="S_exposition_density",
        group="S",
        qtype="score",
        direction="scale",
        instructions_template=(
            "Evaluate the exploratory narrative density and proof thoroughness of "
            "subsection [{block_id}] on the 0-to-2 rubric below."
        ),
        criteria=[
            (
                "0 - Textbook summary collapse: subsection [{block_id}] opens "
                "directly with formal statements or stacks two or more "
                "propositions/theorems with minimal framing prose and terse "
                "compressed proof sketches (~4-15 lines each) reading like a "
                "dense reference handbook."
            ),
            (
                "1 - Compressed or uneven exposition: subsection [{block_id}] "
                "includes brief framing for some statements, yet compresses "
                "proofs tightly, stacks consecutive results with thin transitions, "
                "or drops significantly in explanatory depth compared to an "
                "exploratory lecture note."
            ),
            (
                "2 - Sustained exploratory density: subsection [{block_id}] "
                "develops motivation, intuitive transitions, and step-by-step "
                "derivations generously throughout, so every object, proposition, "
                "and proof step emerges organically from surrounding prose."
            ),
        ],
        prescription=(
            "Restore exploratory exposition density: motivate why each proposition "
            "enters here, connect consecutive results smoothly, and expand "
            "compressed proof sketches to match earlier section granularity."
        ),
    ),
    QuestionTemplate(
        template_id="S_missing_visual_aid",
        group="S",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In subsection [{block_id}], does the exposition rely exclusively on "
            "formulas and prose (containing zero #figure or #flowbox diagrams) "
            "while reasoning through nontrivial spatial geometry, domain "
            "symmetries or reflections, lower-dimensional submanifold or "
            "boundary restriction maps, coordinate projections, or multi-regime "
            "parameter/scale partitions where a schematic figure would "
            "substantially aid visual comprehension?"
        ),
        criteria={
            "true_description": (
                "Subsection [{block_id}] contains zero #figure or #flowbox visual "
                "blocks while its core mathematical argument hinges on spatial "
                "domains, geometric symmetries, boundary/submanifold restriction "
                "maps, or partitioning a domain or parameter space into multiple "
                "distinct asymptotic or geometric regimes."
            ),
            "false_description": (
                "Subsection [{block_id}] either already includes a #figure or "
                "#flowbox diagram illustrating its structure, or is purely "
                "algebraic/analytic with zero spatial domain geometry, boundary "
                "map, or multi-region parameter partition."
            ),
        },
        prescription=(
            "Add a focused CeTZ/Fletcher #figure or #flowbox illustrating the "
            "domain geometry, restriction/symmetry map, or parameter-regime "
            "partition with clear 1:1 labels."
        ),
    ),
    # ------------------------------------------------------------------
    # Group 2: Mathematical Block [B_i] — Tier-1 Reliability & Granularity
    # ------------------------------------------------------------------
    QuestionTemplate(
        template_id="B_hypotheses_complete",
        group="B",
        qtype="noul",
        direction="requirement",
        is_tier1=True,
        instructions_template=(
            "In mathematical block [{block_id}], are all hypotheses required for "
            "the definition, identity, or theorem (including regularity, dimension "
            "or parameter ranges, ambient spaces, and boundary or decay conditions) "
            "explicitly stated or unambiguously inherited from active local context?"
        ),
        criteria={
            "true_description": (
                "Every hypothesis needed for block [{block_id}] to be mathematically "
                "valid—regularity, domains, parameter ranges, ambient spaces, and "
                "boundary or decay conditions—is explicitly stated or clearly fixed "
                "in the immediate surrounding context."
            ),
            "false_description": (
                "Block [{block_id}] omits a necessary regularity, domain, dimension, "
                "parameter, or boundary/decay hypothesis required for the statement "
                "or proof to hold rigorously."
            ),
        },
        prescription=(
            "[Tier-1 Math Gate] Explicitly state all missing hypotheses (regularity, "
            "ambient function space, dimension/parameter bounds, and boundary or "
            "decay conditions) required for the statement and proof."
        ),
    ),
    QuestionTemplate(
        template_id="B_type_index_error",
        group="B",
        qtype="noul",
        direction="defect",
        is_tier1=True,
        instructions_template=(
            "In mathematical block [{block_id}], does the statement or proof "
            "contain an object-type or dimension mismatch, a free or dummy index "
            "collision, a sign or domain error, or a coordinate-dependent formula "
            "used as if coordinate-independent?"
        ),
        criteria={
            "true_description": (
                "Block [{block_id}] contains a concrete mathematical mismatch: "
                "incompatible types or dimensions across an equality/operator, "
                "colliding free/dummy indices, a sign/domain inconsistency, or an "
                "unmarked coordinate-dependent expression treated as intrinsic."
            ),
            "false_description": (
                "All types, dimensions, indices, signs, domains, and coordinate "
                "conventions in block [{block_id}] are mathematically consistent."
            ),
        },
        prescription=(
            "[Tier-1 Math Gate] Fix the type, dimension, index, sign, or coordinate "
            "consistency error so both sides of every identity and operator match "
            "rigorously."
        ),
    ),
    QuestionTemplate(
        template_id="B_unverified_candidate",
        group="B",
        qtype="noul",
        direction="defect",
        is_tier1=True,
        instructions_template=(
            "In mathematical block [{block_id}], does the proof construct a "
            "candidate object to match target conditions and assert the conclusion "
            "directly before discharging the remaining verification, or treat "
            "heuristic intuition or metaphor as a proof step?"
        ),
        criteria={
            "true_description": (
                "Block [{block_id}] treats choosing a candidate ansatz/construction "
                "as sufficient proof while skipping necessary verification steps, "
                "or substitutes informal geometric/physical intuition for formal "
                "deduction."
            ),
            "false_description": (
                "Block [{block_id}] clearly distinguishes assumptions, candidate "
                "constructions, and verified conclusions, discharging every "
                "required verification rigorously and labeling heuristics clearly."
            ),
        },
        prescription=(
            "[Tier-1 Math Gate] Distinguish the candidate construction from the "
            "verified conclusion, discharge all remaining verification obligations "
            "rigorously, and mark any intuition separately from the proof."
        ),
    ),
    QuestionTemplate(
        template_id="B_logical_granularity",
        group="B",
        qtype="score",
        direction="scale",
        instructions_template=(
            "Evaluate the logical reconstructibility (zero-gap granularity) of "
            "mathematical block [{block_id}] on the 0-to-2 rubric below."
        ),
        criteria=[
            (
                "0 - Major logical gaps: in a self-contained proof, nontrivial "
                "identities, signs, limit interchanges, or space-membership "
                "verifications are omitted—or an unproved sub-claim is "
                "dispatched in 1-2 bare assertions with zero citation—so the "
                "reader must invent crucial proof steps independently."
            ),
            (
                "1 - Minor gaps: the overall proof path is visible, yet one or "
                "more nontrivial intermediate steps, symbolic estimates, or rule "
                "justifications are compressed too tightly."
            ),
            (
                "2 - Zero-gap reconstructible: every nontrivial inference, change "
                "of representation, sign/boundary check, and invoked theorem is "
                "made explicit (including standalone definitions or imported "
                "prerequisite lemmas whose proof explicitly cites a bibliography "
                "source `@Ref` or `#project-ref(...)`)."
            ),
        ],
        prescription=(
            "Expand omitted nontrivial steps (representation changes, sign/boundary "
            "checks, limit justifications, or space inclusions) so the reader can "
            "reconstruct every key inference."
        ),
    ),
    QuestionTemplate(
        template_id="B_trivial_algebra_bloat",
        group="B",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In mathematical block [{block_id}], does the derivation expand "
            "elementary arithmetic or mechanically repeat the same routine rule "
            "already demonstrated immediately beforehand across multiple "
            "unnecessary lines?"
        ),
        criteria={
            "true_description": (
                "Block [{block_id}] devotes multiple tedious lines to elementary "
                "arithmetic or mechanical repetition of an identical step already "
                "shown nearby, obscuring the genuine mathematical idea."
            ),
            "false_description": (
                "Block [{block_id}] keeps routine algebra appropriately compact "
                "while reserving space for mathematically substantive steps."
            ),
        },
        prescription=(
            "Compress repetitive elementary arithmetic or repeated rule applications "
            "into a concise step naming the rule while preserving key intermediate "
            "structure."
        ),
    ),
    QuestionTemplate(
        template_id="B_unstructured_multi_check",
        group="B",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In mathematical block [{block_id}], when the statement or proof "
            "establishes two or more distinct structural axioms, sub-claims, or "
            "independent properties (such as existence, uniqueness, continuity, "
            "completeness, density, or multiple algebraic/norm axioms), does it "
            "compress those verifications—or tack on a distinct sub-proof in "
            "1-2 bare sentences—inside one flat prose paragraph omitting clear "
            "sub-goal signposts and explicit symbolic checks?"
        ),
        criteria={
            "true_description": (
                "Block [{block_id}] collapses multiple distinct axioms, "
                "sub-claims, or verification obligations into one dense prose "
                "paragraph or appends a compressed 1-2 sentence sub-proof sketch "
                "with omitted symbolic checks and unclear sub-goal boundaries."
            ),
            "false_description": (
                "Block [{block_id}] either proves a single unified claim/bound, "
                "OR—when verifying multiple axioms or sub-claims—separates each "
                "stage transparently through natural prose transitions ('First', "
                "'Next', 'Finally'), paragraph breaks, and explicit displayed "
                "equations showing how each requirement holds."
            ),
        },
        prescription=(
            "Separate multi-axiom or multi-condition verifications through natural "
            "prose transitions ('First', 'Next', 'Finally'), paragraph breaks, "
            "and explicit displayed equations showing each check symbolically."
        ),
    ),
    QuestionTemplate(
        template_id="B_proof_arc_coherence",
        group="B",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "Reading mathematical block [{block_id}] and its attached "
            "`#proof[...]` sequentially from top to bottom (relying solely on "
            "what is explicitly stated in the text rather than prior textbook "
            "knowledge), at the moment the proof begins a multi-paragraph "
            "auxiliary construction, is the link explaining how that auxiliary "
            "object will produce the statement's target object or identity "
            "still unstated and withheld until a later paragraph—or does a "
            "single proof paragraph bundle separate top-level claims of the "
            "statement together with a multi-paragraph construction?"
        ),
        criteria={
            "true_description": (
                "Reading [{block_id}] and its `#proof[...]` sequentially, "
                "either a multi-paragraph auxiliary construction starts while "
                "the mechanism connecting that auxiliary object to the "
                "statement's target conclusion remains unstated until a later "
                "paragraph, OR separate top-level claims of the statement "
                "(such as uniqueness alongside multi-paragraph existence "
                "setup, or main existence alongside trailing norm/linearity "
                "claims) are bundled into one paragraph."
            ),
            "false_description": (
                "Reading [{block_id}] and its `#proof[...]` sequentially, "
                "before any multi-paragraph auxiliary construction begins the "
                "prose already explains how that auxiliary object will yield "
                "the target conclusion, each intermediate paragraph signposts "
                "its step in that plan, and separate top-level claims of the "
                "statement have clean paragraph boundaries."
            ),
        },
        prescription=(
            "Make the multi-paragraph proof arc natural and constraint-driven: "
            "before starting a multi-paragraph auxiliary construction, motivate "
            "from the target condition why the desired object is forced into "
            "that auxiliary subspace or form (avoiding stiff procedural spoilers "
            "that pre-state the final closed-form formula), carry each "
            "intermediate `#paragraph_tab` paragraph naturally from the prior "
            "output, and give separate top-level claims their own "
            "`#paragraph_tab` boundaries."
        ),
    ),
    QuestionTemplate(
        template_id="B_definition_rationale",
        group="B",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In definition block [{block_id}], does the text introduce a "
            "nontrivial ambient space (such as a generalized distribution space "
            "in place of a classical function space), a weak or distributional "
            "operator in place of a classical derivative, or a specialized weight "
            "structure while both the preceding and immediately following prose "
            "omit the mathematical reason why a simpler candidate breaks down?"
        ),
        criteria={
            "true_description": (
                "Definition [{block_id}] adopts a nontrivial ambient space, "
                "generalized derivative/operator, or specialized weight convention "
                "cold, with both the preceding prose and the paragraph right "
                "after [{block_id}] skipping why simpler classical spaces or "
                "operations are insufficient."
            ),
            "false_description": (
                "Either the prose immediately before or right after [{block_id}] "
                "explains the mathematical limitation that motivates the chosen "
                "ambient space, generalized operator, or weight, OR [{block_id}] "
                "introduces transparent shorthand notation or a direct structural "
                "property whose ingredients are already motivated nearby."
            ),
        },
        prescription=(
            "Immediately before or right after this #definition, explain why a "
            "simpler classical space or operator is insufficient and what "
            "mathematical requirement each nontrivial ingredient serves."
        ),
    ),
    QuestionTemplate(
        template_id="B_title_purity",
        group="B",
        qtype="noul",
        direction="defect",
        document_only=True,
        instructions_template=(
            "In mathematical block [{block_id}], does a theorem, proposition, "
            "lemma, definition, or note header omit a descriptive `title:` "
            "argument altogether, or embed semicolons, author/book citations, or "
            "external textbook theorem/proposition/section numbers inside `title:` "
            "instead of a clean standalone mathematical noun phrase?"
        ),
        criteria={
            "true_description": (
                "Block [{block_id}] either omits `title:` on a `#definition`, "
                "`#lemma`, `#proposition`, `#theorem`, or `#note` call, or "
                "places semicolons, bibliographic/author names, or textbook "
                "numbering (such as 'Proposition 1.2' or 'Chapter 3') inside "
                "the `title:` argument."
            ),
            "false_description": (
                "Block [{block_id}] provides a clean, standalone mathematical "
                "noun-phrase `title:` (keeping any literature citations in "
                "prose or `#footnote[...]`), or is a standalone `#proof` block."
            ),
        },
        prescription=(
            "Supply a concise mathematical noun-phrase `title:` free of "
            "semicolons, author names, and textbook numbering; move source "
            "citations into prose or `#footnote[...]`."
        ),
    ),
    # ------------------------------------------------------------------
    # Group 3: Display Equation [E_i] — Purpose, Spatial Deixis, Echo
    # ------------------------------------------------------------------
    QuestionTemplate(
        template_id="E_role",
        group="E",
        qtype="choice",
        direction="router",
        instructions_template=(
            "Classify the mathematical role of display equation block [{block_id}]."
        ),
        criteria={
            "nontrivial_derivation": (
                "Initiates or pivots a major multi-step maneuver, change of "
                "representation, nontrivial decomposition, integration by parts, "
                "or delicate estimate whose strategic choice is non-obvious."
            ),
            "operator_transfer": (
                "A concise (often one-line) proof-step equation applying an "
                "operator, isomorphism, duality pairing, norm equivalence, or "
                "previously proved theorem to pass a property, sequence, limit, "
                "or bound between spaces or representations."
            ),
            "simple_definition": (
                "Strictly states a standalone symbol/object definition (:=), "
                "theorem/proposition statement formula, pure algebraic "
                "simplification inside an already-motivated chain, or bare "
                "concluding summary."
            ),
        },
    ),
    QuestionTemplate(
        template_id="E_purpose_stated_before",
        group="E",
        qtype="noul",
        direction="requirement",
        instructions_template=(
            "Before display equation [{block_id}] (either in the immediately "
            "preceding sentence or in the governing subgoal of the active "
            "paragraph or #flowbox visual chain), does the text state the "
            "mathematical purpose—why this quantity, transformation, or estimate "
            "is introduced to advance the active goal—rather than dropping the "
            "formula after only a bare mechanical cue or parameter convention?"
        ),
        criteria={
            "true_description": (
                "Before equation [{block_id}], the surrounding prose or active "
                "paragraph subgoal makes clear what mathematical job this "
                "formula, transformation, or bound performs (including 'To "
                "verify ..., compute:', an intermediate step inside an "
                "already-motivated multi-step calculation, or a step inside an "
                "introduced #flowbox derivation chain)."
            ),
            "false_description": (
                "Neither the sentence introducing equation [{block_id}] nor the "
                "active paragraph explains why this formula or bound is being "
                "formed; instead, [{block_id}] appears cold after only a bare "
                "mechanical rule name, parameter convention, or algebraic "
                "announcement (such as 'With this convention,', 'Applying "
                "Theorem X gives', or 'Pulling back the form gives'), leaving "
                "its strategic purpose unstated."
            ),
        },
        prescription=(
            "Before the display equation, state the mathematical purpose (what "
            "this step achieves for the active subgoal) rather than only naming "
            "the mechanical operation or rule being applied."
        ),
    ),
    QuestionTemplate(
        template_id="E_spatial_deixis_prose",
        group="E",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In the prose immediately before or after display equation [{block_id}], "
            "does the text verbally point to spatial positions inside the formula "
            "(such as 'the first term on the right-hand side', 'the denominator "
            "of the second fraction', 'the outer sum', or verbally mapping pieces "
            "on the right-hand side to pieces on the left-hand side) in a way "
            "that forces the reader's eyes back and forth between prose and equation?"
        ),
        criteria={
            "true_description": (
                "Surrounding prose refers to parts of equation [{block_id}] using "
                "spatial/positional pointers ('first term on the right-hand side', "
                "'second integral', 'the two terms in ... come from', 'the "
                "right-hand side weights ... while the left-hand side') requiring "
                "visual cross-referencing instead of in-place annotations or "
                "named symbols."
            ),
            "false_description": (
                "Equation [{block_id}] communicates term roles directly via "
                "in-place mannot annotations, named intermediate symbols, or "
                "self-evident structure, free of positional pointer prose."
            ),
        },
        prescription=(
            "Remove post-equation positional prose pointing at sub-terms and attach "
            "in-place mannot annotations (`mark`/`markub` + `#annot`) directly "
            "inside the display equation, or introduce a named intermediate symbol."
        ),
    ),
    QuestionTemplate(
        template_id="E_equation_echo",
        group="E",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "Immediately after display equation [{block_id}], does the prose "
            "strictly repeat the symbols of the equation back verbatim in English "
            "words while contributing zero new conceptual, geometric, or "
            "structural takeaway?"
        ),
        criteria={
            "true_description": (
                "The sentence right after equation [{block_id}] only translates "
                "the formula symbol-by-symbol back into words redundantly, "
                "offering zero conceptual interpretation, structural takeaway, "
                "or logical transition."
            ),
            "false_description": (
                "The text after equation [{block_id}] highlights a structural "
                "consequence, interprets the meaning, states an immediate "
                "implication ('Thus...', 'In other words...'), or proceeds "
                "directly to the next step."
            ),
        },
        prescription=(
            "Replace the symbol-by-symbol verbal echo after the equation with a "
            "brief note on the structural change (what cancelled, moved, or "
            "became visible), or delete the redundant sentence."
        ),
    ),
    # ------------------------------------------------------------------
    # Group 4: Prose Paragraph [P_i] — Formula-First, Lexical Lock, Voice
    # ------------------------------------------------------------------
    QuestionTemplate(
        template_id="P_verbal_algebra",
        group="P",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In prose paragraph [{block_id}], does the text narrate algebraic "
            "rearrangements, factorizations, reciprocal-factor insertions, "
            "cancellations, coefficient or exponent comparisons, substitution "
            "mechanics, or multi-step inequality arguments through verbal "
            "prose sentences—including long prose clauses sprinkled with "
            "scattered inline math fragments while leaving the actual "
            "factored equality or inequality chain unwritten—where 1-2 "
            "explicit display equations would be immediately clearer?"
        ),
        criteria={
            "true_description": (
                "Paragraph [{block_id}] narrates algebraic estimates, "
                "factorizations, reciprocal-factor insertions, cancellations, "
                "expansion-term counting, exponent/factor bounds, or a "
                "two-direction algebraic proof sketch in prose sentences "
                "(even when sprinkled with scattered inline symbols while "
                "leaving the resulting equality or inequality itself "
                "unwritten) instead of displaying a concise 1-2 line symbolic "
                "derivation or inequality chain."
            ),
            "false_description": (
                "Paragraph [{block_id}] uses prose for conceptual motivation, "
                "strategy, or geometric interpretation, while concrete "
                "algebraic factorizations, bounds, counts, and manipulations "
                "appear in explicit display equations (with inline math "
                "reserved for a single brief relation, membership condition, "
                "or short equality)."
            ),
        },
        prescription=(
            "Replace the verbose algebraic narration (including prose clauses "
            "sprinkled with scattered inline math fragments) with one or two "
            "explicit display equations or an inequality chain so the "
            "factored identity or bound is visible at a glance."
        ),
    ),
    QuestionTemplate(
        template_id="P_lexical_drift",
        group="P",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In prose paragraph [{block_id}], does the text rename a previously "
            "defined mathematical object using a different informal noun or "
            "figurative nickname across nearby discussion, rather than keeping "
            "its established canonical term?"
        ),
        criteria={
            "true_description": (
                "Paragraph [{block_id}] refers to a mathematical object that "
                "already has an established name earlier in the section/glossary "
                "using an inconsistent informal noun or figurative synonym "
                "(such as switching unannounced among informal labels like "
                "'kernel', 'propagator', 'influence factor', or 'transfer "
                "modifier') omitting any alias declaration."
            ),
            "false_description": (
                "Paragraph [{block_id}] consistently uses the established canonical "
                "term for each mathematical object (or explicitly declares a "
                "standard literature alias once)."
            ),
        },
        prescription=(
            "Lock terminology to the single canonical name established earlier in "
            "the section and remove unannounced figurative synonyms."
        ),
    ),
    QuestionTemplate(
        template_id="P_fuzzy_metaphor_verb",
        group="P",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "Does ANY sentence or clause in prose paragraph [{block_id}] use a "
            "vague colloquial adjective or unexplained metaphor verb (such as "
            "'harmless', 'absorbs', 'kills', 'tames', 'eats', 'beats', 'cancels "
            "nicely', 'twists', 'distorts', or 'warps') to describe a "
            "mathematical effect, claim, or motivation while omitting the "
            "exact mathematical formula or predicate for that specific effect?"
        ),
        criteria={
            "true_description": (
                "At least one sentence or clause in paragraph [{block_id}] uses "
                "an imprecise colloquial adjective or metaphor verb ('harmless', "
                "'absorbs', 'kills', 'tames', 'eats', 'twists', 'distorts', "
                "'warps', etc.) to describe a mathematical effect or claim "
                "without explicitly writing the exact mathematical operation, "
                "formula, bound, vanishing, or invariance for that specific "
                "effect—merely having formulas elsewhere in the paragraph does "
                "not excuse an unexplained metaphor verb (e.g., saying an "
                "operator or inner product 'distorts' or 'twists' an object "
                "without writing the explicit transformation formula is True). "
                "Standard mathematical verbs such as "
                "'embeds', 'induces', 'preserves', 'factors', 'extends', "
                "'restricts', or clearly marked intuition paired immediately "
                "with the exact formula for that metaphor are False."
            ),
            "false_description": (
                "Every mathematical claim, motivation, and proof step in "
                "paragraph [{block_id}] uses precise mathematical predicates and "
                "standard terminology, and any intuitive metaphor is paired "
                "immediately with the exact formula or operation for that "
                "specific effect."
            ),
        },
        prescription=(
            "Replace vague colloquial or metaphorical predicates ('harmless', "
            "'absorbs', 'kills', 'tames', 'twists', 'distorts') with the exact "
            "mathematical operation or statement (e.g., an explicit formula, "
            "operator conjugation, boundedness, cancellation, vanishing, or "
            "invariance), or pair an explicitly marked intuition remark "
            "immediately with the exact formula."
        ),
    ),
    QuestionTemplate(
        template_id="P_unlinked_mention",
        group="P",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In prose paragraph [{block_id}], does any sentence verbally point "
            "back to a result, construction, operator, or estimate from an "
            "earlier subsection, an earlier proof, or an unlinked external "
            "discussion (such as 'in an earlier subsection', 'in the preceding "
            "subsection', 'used earlier', 'in the earlier proof', or 'as "
            "established above') while omitting an explicit @label, "
            "#(s.ref)(\"...\"), or #project-ref(...) citation identifying that "
            "recalled item?"
        ),
        criteria={
            "true_description": (
                "Paragraph [{block_id}] contains a vague verbal back-reference "
                "to an earlier subsection, earlier proof, previously introduced "
                "symbol, or unlinked external discussion ('in an earlier "
                "subsection', 'in the preceding subsection', 'used earlier', "
                "'in the earlier ... proof', 'as shown above') where THAT "
                "specific recalled item carries zero explicit @label, "
                "#(s.ref)(\"...\"), or #project-ref(...) citation and is not "
                "restated self-containedly on the spot."
            ),
            "false_description": (
                "Paragraph [{block_id}] either makes zero unlinked verbal "
                "back-references, OR attaches an explicit @label, "
                "#(s.ref)(\"...\"), or #project-ref(...) link to the recalled "
                "item, OR refers anaphorically ('that proof', 'the bound just "
                "cited') to an explicit citation already given in the same or "
                "immediately preceding paragraph, OR restates the recalled "
                "definition/formula in full right there, OR serves as a "
                "forward-looking section/subsection roadmap."
            ),
        },
        prescription=(
            "Replace vague verbal back-references ('earlier subsection', 'shown "
            "above', 'used earlier', 'in the earlier proof') with an explicit "
            "`@label`, `#(s.ref)(\"...\")`, or `#project-ref(...)` citation "
            "(adding `#(s.tag)(\"...\")` to the referenced equation or result if "
            "untagged), or state the context self-containedly."
        ),
    ),
    QuestionTemplate(
        template_id="P_missing_state_gap",
        group="P",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "When paragraph [{block_id}] opens a major new multi-step sub-proof "
            "(such as completeness, density, or global existence) immediately "
            "after a distinct earlier claim was finished, does [{block_id}] jump "
            "cold into symbol manipulation (such as 'Next, we prove X. Let "
            "(x_k) be...' or a bare 2-sentence sub-proof 'For X, approximate...') "
            "while leaving completely unstated why this step is needed or how "
            "the chosen starting object connects to the target claim?"
        ),
        criteria={
            "true_description": (
                "Paragraph [{block_id}] launches a major new sub-proof or "
                "compressed 1-2 sentence verification cold ('Next, we verify X. "
                "Let ...', 'For X, approximate ...') jumping straight into "
                "objects and symbols with zero explanation of what remains to be "
                "established or how the chosen maneuver reaches the conclusion."
            ),
            "false_description": (
                "Paragraph [{block_id}] either continues an ongoing multi-step "
                "derivation, states its local goal or motivating question "
                "naturally ('Let us now check whether...', 'To verify ..., first "
                "let us check ...', 'To use ..., we express ...', 'Now let us "
                "show that ...'), serves as routine setup/closing prose, OR "
                "explains both what remains to be proved and the strategy/path "
                "leading to the target."
            ),
        },
        prescription=(
            "Before launching into the new construction or sub-proof stage, weave "
            "the state-gap and proof roadmap naturally into the opening sentence: "
            "name what is already proved vs. still missing, and preview the "
            "strategy and subgoals."
        ),
    ),
    QuestionTemplate(
        template_id="P_repeated_tool_no_contrast",
        group="P",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In prose paragraph [{block_id}], does the argument invoke the same "
            "theorem, operator, pairing, or identity two or more times for "
            "distinct or opposite roles—such as pushing a hypothesis forward "
            "into an auxiliary space and later pulling a limit or estimate "
            "back—while introducing the reuse with only a bare mechanical cue "
            "that omits the contrast between those two roles or directions?"
        ),
        criteria={
            "true_description": (
                "Paragraph [{block_id}] applies the same theorem, operator, or "
                "identity at least twice for distinct or opposite jobs (such as "
                "mapping hypotheses forward into a reference space and later "
                "applying the same relation in reverse to recover convergence or "
                "bounds in the original space) while introducing the repeated "
                "application with only a bare mechanical phrase ('Applying the "
                "identity again gives...') and leaving the contrast in role or "
                "direction unstated."
            ),
            "false_description": (
                "Paragraph [{block_id}] either invokes each theorem, operator, "
                "or identity in at most one role, OR explicitly contrasts the "
                "distinct roles or directions whenever the same tool is reused."
            ),
        },
        prescription=(
            "When reusing the same theorem, operator, or identity in a distinct "
            "or opposite role (such as forward transfer vs. backward recovery), "
            "explicitly state the new purpose and contrast it with the earlier "
            "application."
        ),
    ),
    QuestionTemplate(
        template_id="P_voice_clarity",
        group="P",
        qtype="score",
        direction="scale",
        instructions_template=(
            "Evaluate the prose clarity and collaborative exploratory voice of "
            "paragraph [{block_id}] on the 0-to-2 rubric below."
        ),
        criteria=[
            (
                "0 - Awkward or opaque prose: ungrammatical phrasing, "
                "pedantic/archaic diction, or unanswered rhetorical filler "
                "questions."
            ),
            (
                "1 - Dry textbook tone: grammatically acceptable, yet stiffly "
                "passive, overly impersonal, or wordy."
            ),
            (
                "2 - Plain, crisp collaborative explorer voice: short active "
                "concrete sentences with natural collaborative phrasing ('we', "
                "'let's'), flowing prose transitions, and technical precision."
            ),
        ],
        prescription=(
            "Rewrite into short, active, natural English in a collaborative "
            "explorer tone ('we', 'let's'), removing awkward phrasing or "
            "unanswered rhetorical questions."
        ),
    ),
    QuestionTemplate(
        template_id="P_missing_justification",
        group="P",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In prose paragraph [{block_id}], does the text assert a nontrivial "
            "mathematical claim, inequality, isomorphism, converse, or theorem "
            "application (such as invoking a representation theorem, duality "
            "identification, or limiting argument) as an established fact while "
            "skipping essential intermediate reasoning steps, required "
            "hypotheses, or explicit citations?"
        ),
        criteria={
            "true_description": (
                "Paragraph [{block_id}] asserts a nontrivial mathematical claim, "
                "bound, equivalence, isomorphism, converse, or theorem "
                "application (such as invoking a representation theorem, duality "
                "identification, operator transport, or limiting argument) as "
                "established while collapsing the argument into bare assertions "
                "that skip essential intermediate steps, algebraic or analytic "
                "verifications, or required hypotheses and omit any explicit "
                "citation or immediately following proof."
            ),
            "false_description": (
                "Paragraph [{block_id}] either shows the essential intermediate "
                "steps and hypotheses for its mathematical claims, backs imported "
                "facts with an explicit `@label`, `#(s.ref)(...)`, "
                "`#project-ref(...)`, or bibliography citation, serves strictly "
                "as an intuitive forward preview of a theorem proved immediately "
                "afterward (whereas asserting an unproved embedding, "
                "identification, or category inclusion as already established "
                "inside transition prose still requires explicit steps or "
                "citation), or contains only routine setup or transition prose."
            ),
        },
        prescription=(
            "Justify the nontrivial mathematical claim, bound, isomorphism, or "
            "converse explicitly by stating the required hypotheses and showing "
            "the essential intermediate steps (or adding an explicit citation or "
            "formal proposition and proof)."
        ),
    ),
    QuestionTemplate(
        template_id="P_footnote_spam",
        group="P",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In prose paragraph [{block_id}], do `#footnote[...]` notes clutter "
            "the text by explaining elementary arithmetic or routine definitions "
            "repetitively across consecutive lines where concise main-text prose "
            "would suffice?"
        ),
        criteria={
            "true_description": (
                "Paragraph [{block_id}] attaches `#footnote[...]` notes "
                "repetitively to elementary algebra, trivial steps, or multiple "
                "consecutive sentences where a single brief main-text remark "
                "would be cleaner."
            ),
            "false_description": (
                "Any `#footnote[...]` in paragraph [{block_id}] is used "
                "sparingly for a genuinely helpful bibliographic reference, "
                "convention note, or side remark."
            ),
        },
        prescription=(
            "Remove redundant footnotes on elementary algebra or routine steps "
            "and consolidate recurring side remarks into concise main-text prose."
        ),
    ),
    QuestionTemplate(
        template_id="P_transition_motivation",
        group="P",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "Immediately following a concluded theorem, proposition, lemma, "
            "definition, or proof, does prose paragraph [{block_id}] launch "
            "into a new concept, pairing, duality, construction, or formal "
            "assertion while omitting a grounded conceptual bridge—either "
            "starting cold, substituting a hollow convention assertion (such "
            "as calling a topic 'the natural next step'), jumping directly "
            "to a new ambient category in a compressed question while skipping "
            "the intermediate embedding or pairing premise, or posing a "
            "question and immediately dropping a nontrivial candidate space, "
            "pairing, or operator formula before explaining what constraint "
            "from the preceding setup motivates that specific choice?"
        ),
        criteria={
            "true_description": (
                "Paragraph [{block_id}] immediately follows a concluded result, "
                "definition, or proof and (a) introduces a new concept, "
                "pairing, duality, operator, or assertion cold, OR (b) relies "
                "on a hollow convention assertion (such as declaring a topic "
                "'the natural next step' or 'a standard question to ask') "
                "instead of a concrete unresolved limitation from the "
                "preceding result, OR (c) poses a compressed transition "
                "question jumping to a new ambient category while skipping the "
                "intermediate embedding or pairing premise linking them, OR "
                "(d) poses a question and immediately proposes a nontrivial "
                "candidate space, pairing, or operator formula as a spoiler "
                "while leaving unstated what constraint or cancellation "
                "motivates that specific candidate."
            ),
            "false_description": (
                "Paragraph [{block_id}] either interprets or reflects on the "
                "just-proved result (a remark, direct consequence, or "
                "structural takeaway), OR articulates a concrete unresolved "
                "mathematical limitation or question grounded in the preceding "
                "result together with any intermediate embedding or pairing "
                "premise—and when proposing a nontrivial candidate space, "
                "pairing, or operator, explains first what constraint, "
                "symmetry, or cancellation leads to that candidate—OR smoothly "
                "previews the following subsection."
            ),
        },
        prescription=(
            "Ground this transition in a concrete unresolved limitation or "
            "question arising from the preceding result (removing hollow "
            "convention assertions such as 'the natural next step'), state "
            "any intermediate embedding or pairing premise before introducing "
            "a new category, and when proposing a nontrivial candidate space, "
            "pairing, or operator, derive it from the constraint or "
            "cancellation that motivates that choice rather than dropping the "
            "candidate as a spoiler."
        ),
    ),
    QuestionTemplate(
        template_id="P_register_shorthand",
        group="P",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In prose paragraph [{block_id}], does the exposition rely on "
            "unintroduced seminar slang, colloquial domain shorthand (such as "
            "'on the Fourier side', 'by standard yoga', or 'morally speaking'), "
            "or an unannounced metaphorical term borrowed from a different "
            "subfield in place of terminology established in the document and "
            "glossary?"
        ),
        criteria={
            "true_description": (
                "Paragraph [{block_id}] uses informal seminar shorthand ('on the "
                "Fourier side', 'by standard yoga', 'morally speaking'), an "
                "undefined specialist colloquialism, or an unannounced "
                "cross-subfield metaphor instead of the established vocabulary "
                "of the document and project register."
            ),
            "false_description": (
                "Paragraph [{block_id}] uses plain, standard mathematical prose "
                "aligned with the established terminology of the document and "
                "project register, or explicitly defines a new term on first use."
            ),
        },
        prescription=(
            "Replace informal seminar shorthand or unannounced cross-field "
            "slang with explicit terminology established in the document (for "
            "example, 'under the Fourier transform' or 'in the frequency variable')."
        ),
    ),
    QuestionTemplate(
        template_id="P_missing_paragraph_break",
        group="P",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "In prose or proof paragraph [{block_id}], does the unbroken block "
            "merge two or more distinct logical topics, independent sub-claims, "
            "separate proof directions (such as forward vs. converse, existence "
            "vs. uniqueness, or checking multiple independent properties), or "
            "major conceptual transitions that clearly require a paragraph break "
            "with a blank line and `#paragraph_tab`?"
        ),
        criteria={
            "true_description": (
                "Paragraph [{block_id}] packs two or more separate logical topics, "
                "independent sub-proofs, distinct proof directions, or major "
                "argumentative shifts into one unbroken block of text that should "
                "be split at the logical transition using a blank line and "
                "`#paragraph_tab`."
            ),
            "false_description": (
                "Paragraph [{block_id}] develops one cohesive topic, a single "
                "unified derivation chain, or one focused sub-goal—even if "
                "thorough or multi-sentence—so keeping it as a single paragraph "
                "is natural and clear."
            ),
        },
        prescription=(
            "Split this paragraph at the logical topic or sub-proof transition "
            "using a blank line followed by #paragraph_tab so each distinct "
            "argument or sub-goal begins cleanly."
        ),
    ),
    QuestionTemplate(
        template_id="P_spurious_paragraph_break",
        group="P",
        qtype="noul",
        direction="defect",
        instructions_template=(
            "Does the `#paragraph_tab` opening paragraph [{block_id}] split "
            "the text mid-argument—detaching a grammatically or logically "
            "dependent continuation (such as a 'where ...', 'with ...', or "
            "'here ...' symbol explanation, a brief direct follow-up, or a "
            "one-sentence closing conclusion of the immediately preceding "
            "display equation or sentence) into a separate paragraph when it "
            "belongs continuously inside the preceding paragraph?"
        ),
        criteria={
            "true_description": (
                "The `#paragraph_tab` starting paragraph [{block_id}] breaks a "
                "continuous equation explanation or single argument mid-stream, "
                "detaching a dependent clause ('where ...', 'with ...', "
                "'here ...'), immediate symbol gloss, or tight one-sentence "
                "wrap-up of the immediately preceding display equation or "
                "sentence into an artificially fragmented paragraph."
            ),
            "false_description": (
                "Paragraph [{block_id}] appropriately starts a distinct "
                "paragraph—such as opening prose after a heading, theorem, "
                "proof, or figure, OR introducing a new step, transition, "
                "motivating remark, geometric/analytic takeaway, or sub-goal "
                "after a complete preceding paragraph."
            ),
        },
        prescription=(
            "Remove the unnecessary #paragraph_tab break and merge this "
            "continuation directly into the preceding paragraph so the equation "
            "or argument flows without artificial fragmentation."
        ),
    ),
    # ------------------------------------------------------------------
    # Group 5: Reference [R_i] — Tier-1 Support & Local Reconnection
    # ------------------------------------------------------------------
    QuestionTemplate(
        template_id="R_supports_claim",
        group="R",
        qtype="noul",
        direction="requirement",
        is_tier1=True,
        instructions_template=(
            "At reference [{block_id}] (note that [Target_{block_id}] shows only "
            "the target statement block and omits its following `#proof[...]` "
            "body), is the citation mathematically compatible with "
            "[Target_{block_id}]—counting bibliography entries, definitions "
            "cited for notation, lemmas/propositions/theorems cited for basis "
            "constructions, cutoffs, or intermediate bounds established inside "
            "their unshown `#proof[...]`, and uniqueness/density/identity "
            "corollaries as supported?"
        ),
        criteria={
            "true_description": (
                "The citation at [{block_id}] is mathematically consistent with "
                "[Target_{block_id}]: [Target_{block_id}] states the invoked "
                "result, is a bibliography entry ('Bibliography (...)'), is a "
                "definition cited for notation, is a `#lemma`/`#proposition`/"
                "`#theorem` whose unshown `#proof[...]` plausibly establishes "
                "the recalled basis/cutoff/decay ingredient, or states a "
                "density/uniqueness/formula principle used as an immediate "
                "corollary in the surrounding text."
            ),
            "false_description": (
                "The resolved target [Target_{block_id}] explicitly contradicts "
                "the text's mathematical assertion (wrong sign, wrong direction, "
                "violated explicit hypothesis, or completely unrelated subject "
                "matter), or is strictly a `#definition[...]` block cited as if "
                "it proved a deep theorem with zero proof."
            ),
        },
        prescription=(
            "[Tier-1 Math Gate] Point the reference to the exact equation or "
            "theorem that establishes the claimed property, or add the short "
            "explicit deduction connecting the cited definition to the claim."
        ),
    ),
    QuestionTemplate(
        template_id="R_local_reconnection",
        group="R",
        qtype="noul",
        direction="requirement",
        instructions_template=(
            "At reference [{block_id}], is the reader able to identify what "
            "object, formula, or property is being invoked locally—either "
            "because the text briefly restates its role/property beside the "
            "reference or because the reference is a bibliography citation or "
            "an active object already visible in the immediate derivation?"
        ),
        criteria={
            "true_description": (
                "At reference [{block_id}], the reader can keep reading locally "
                "without jumping back: either the text briefly names the symbol's "
                "role, formula, or property beside the citation, OR the citation "
                "is a standard bibliography reference or an inline footnote/"
                "continuation referring to an equation already active right nearby."
            ),
            "false_description": (
                "After a topic shift, subsection transition, or long intervening "
                "discussion, reference [{block_id}] drops a bare tag or label "
                "alone ('by @label', 'from #(s.ref)(...)') leaving the reader "
                "unable to tell what formula or property is being invoked."
            ),
        },
        prescription=(
            "Beside the reference, briefly restate the symbol's role or the exact "
            "formula/property being applied so the reader can follow without "
            "jumping back."
        ),
    ),
    # ------------------------------------------------------------------
    # Group 6: Visual & Annotation [V_i] — Value, 1:1 Mapping, Legibility
    # ------------------------------------------------------------------
    QuestionTemplate(
        template_id="V_nontrivial_value",
        group="V",
        qtype="noul",
        direction="requirement",
        instructions_template=(
            "In visual or annotation block [{block_id}], does the diagram, "
            "#flowbox, #figure, or in-place mannot annotation clarify a genuine "
            "structural, geometric, or multi-term relationship (rather than "
            "decorating a trivial elementary identity or bare axes)?"
        ),
        criteria={
            "true_description": (
                "Visual block [{block_id}] aids mathematical comprehension: "
                "including #flowbox dependency/derivation chains, geometric or "
                "schematic #figure diagrams with explanatory captions, paired "
                "colors for term cancellations, or in-place mannot annotations "
                "explaining operator scope, domain meaning, or nontrivial term "
                "roles."
            ),
            "false_description": (
                "Visual block [{block_id}] is pure decorative clutter attached to "
                "an elementary algebraic identity (such as expanding a basic "
                "square or splitting an obvious product), bare unlabeled axes, "
                "or a routine arithmetic step already immediately obvious."
            ),
        },
        prescription=(
            "Remove decorative visual clutter on trivial algebra or bare axes, "
            "reserving mannot, #flowbox, and CeTZ figures for genuinely "
            "nontrivial structural or geometric relationships."
        ),
    ),
    QuestionTemplate(
        template_id="V_unambiguous_mapping",
        group="V",
        qtype="noul",
        direction="requirement",
        instructions_template=(
            "In visual or annotation block [{block_id}], do the labels, arrows, "
            "and caption establish an unambiguous one-to-one correspondence "
            "between every visual element (lines, arrows, regions, colors, "
            "markers) and the mathematical object or relation it represents?"
        ),
        criteria={
            "true_description": (
                "Every arrow, curve, shaded region, color highlight, and label in "
                "visual block [{block_id}] maps cleanly 1:1 to a clearly named "
                "mathematical object, term, or relation via labels or caption."
            ),
            "false_description": (
                "One or more visual elements (arrows, regions, lines, colors, or "
                "anchors) in block [{block_id}] are unlabeled, ambiguous, or "
                "unclear in how they correspond to the surrounding mathematics."
            ),
        },
        prescription=(
            "Label every arrow, region, curve, and color highlight explicitly "
            "(and explain the correspondence in the caption) so every visual "
            "element has an unambiguous 1:1 mathematical meaning."
        ),
    ),
    QuestionTemplate(
        template_id="V_rendered_legibility",
        group="V",
        qtype="score",
        direction="scale",
        multimodal_only=True,
        instructions_template=(
            "Inspecting both the Light Theme and Dark Theme rendered page images "
            "(using the [Rendered Page Index] when present) for block "
            "[{block_id}], evaluate its rendered layout legibility, "
            "display-equation right-margin fit, equation-tag/annotation overlap, "
            "and light/dark background contrast on the 0-to-2 rubric below."
        ),
        criteria=[
            (
                "0 - Severe layout or theme-contrast defect: a display equation "
                "in [{block_id}] overflows the right page margin or collides "
                "with an equation tag/number; labels, arrows, or formulas "
                "overlap; an annotation splits brokenly across a page break; or "
                "dark-theme/light-theme contrast leaves symbols or strokes "
                "illegible."
            ),
            (
                "1 - Cramped or busy layout: mathematically readable on both "
                "Light and Dark pages with equations inside margins, yet spacing "
                "is tight, leader lines cross awkwardly, or visual flow feels "
                "crowded."
            ),
            (
                "2 - Clean publication legibility: crisp alignment, generous "
                "margins with zero display-equation overflow or tag collision, "
                "clear contrast on both Light and Dark backgrounds, and "
                "effortless visual scanning."
            ),
        ],
        prescription=(
            "Break or realign wide display equations so they stay comfortably "
            "within right margins without colliding with equation tags, adjust "
            "mannot/CeTZ offsets to eliminate overlap, and ensure strokes/text "
            "remain high-contrast on both Light and Dark theme backgrounds."
        ),
    ),
)

TEMPLATES_BY_ID: dict[str, QuestionTemplate] = {
    tpl.template_id: tpl for tpl in QUESTION_TEMPLATES
}

TEMPLATES_BY_GROUP: dict[BlockKind, tuple[QuestionTemplate, ...]] = {
    kind: tuple(tpl for tpl in QUESTION_TEMPLATES if tpl.group == kind)
    for kind in ("S", "B", "E", "P", "R", "V")
}


_READER_TOOL_CONTRAST = replace(
    TEMPLATES_BY_ID["P_repeated_tool_no_contrast"],
    instructions_template=(
        "Read the surrounding argument, including the adjacent paragraphs. At the "
        "point where [{block_id}] REUSES an earlier theorem, identity or operator "
        "for a different job, is the change in role left unexplained? Assign this "
        "defect only to the paragraph containing the second application. A first "
        "application needs no prediction of a later one. Determine the roles from "
        "the mathematics; count distinct applications, not repeated symbols."
    ),
    criteria={
        "true_description": (
            "The marked paragraph performs a second application in a different "
            "direction or for a different goal. The text around that application "
            "merely says to apply the tool again, without explaining how its job "
            "differs from its first use."
        ),
        "false_description": (
            "The marked paragraph contains only the first use, or the applications "
            "serve the same purpose, or the text in this or an adjacent paragraph "
            "explains how the second use changes the goal or direction. A contrast "
            "given when returning from an auxiliary space suffices for both uses."
        ),
    },
)


def build_reader_questions(doc: ParsedDocument) -> list[QuestionSpec]:
    """Build lightweight Sequential Reader Pass questions (plus post-result transition checks) for `reader-check`."""
    questions: list[QuestionSpec] = []
    seen_keys: set[str] = set()

    for block in doc.blocks:
        if block.kind not in ("P", "E"):
            continue
        if block.kind == "P" and bool(block.metadata.get("in_statement", False)):
            continue
        if block.kind == "P":
            is_in_proof = bool(block.metadata.get("in_proof", False))
            is_discourse = bool(block.metadata.get("reader_discourse_candidate", False))
            is_transition = bool(block.metadata.get("reader_transition_candidate", False))
            run_core_reader = is_in_proof or is_discourse or (not is_transition)
            for tpl in TEMPLATES_BY_GROUP.get("P", ()):
                if tpl.template_id in READER_CHECK_TEMPLATE_IDS and run_core_reader:
                    reader_tpl = _READER_TOOL_CONTRAST if tpl.template_id == "P_repeated_tool_no_contrast" else tpl
                    spec = reader_tpl.instantiate(block.block_id)
                    if reader_tpl is _READER_TOOL_CONTRAST and is_in_proof:
                        index = block.metadata.get("proof_paragraph_index")
                        if index == 1:
                            spec.instructions += (
                                " This is the first proof paragraph. Judge a reuse here "
                                "only if this paragraph itself performs both jobs."
                            )
                        elif index is not None:
                            spec.instructions += (
                                " Compare this application with the earlier proof paragraphs. "
                                "Distinguish the purpose of this tool from the purpose of "
                                "other tools in the paragraph. An equation "
                                "alone does not explain a change of role: a bare 'apply the "
                                "identity again' with no prose linking the roles is a defect. "
                                "Score the contrast independently of the purpose-before-operation "
                                "check. A reader being able to infer the two jobs from the formulas "
                                "does not count as the author explaining their relationship."
                            )
                elif tpl.template_id in READER_TRANSITION_TEMPLATE_IDS and is_transition:
                    spec = tpl.instantiate(block.block_id)
                else:
                    continue
                if spec.key not in seen_keys:
                    seen_keys.add(spec.key)
                    questions.append(spec)
            continue

        for tpl in TEMPLATES_BY_GROUP.get(block.kind, ()):
            if tpl.template_id not in READER_CHECK_TEMPLATE_IDS:
                continue
            spec = tpl.instantiate(block.block_id)
            if spec.key not in seen_keys:
                seen_keys.add(spec.key)
                questions.append(spec)

    return questions


_MISSING_BREAK_MIN_WORDS = 55
_MISSING_BREAK_MIN_SENTENCES = 3
_PROSE_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_MATH_SPAN_RE = re.compile(r"\$[^$]*\$", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_MACRO_HEAD_RE = re.compile(r"#(?:\([^)]*\)|[A-Za-z_][A-Za-z0-9_.-]*)(?:\([^)]*\))?")
_SENTENCE_END_RE = re.compile(r"[.!?]+(?:\s+|$)")


def _extract_plain_prose_for_counting(text: str) -> str:
    """Strip comments, math spans (preserving trailing sentence period), and macro heads."""
    s = _BLOCK_COMMENT_RE.sub(" ", text)
    s = _LINE_COMMENT_RE.sub(" ", s)
    s = _MATH_SPAN_RE.sub(
        lambda m: ". " if re.search(r"[.!?]\s*\$$", m.group(0)) else " ",
        s,
    )
    s = _MACRO_HEAD_RE.sub(" ", s)
    s = re.sub(r"<[A-Za-z][A-Za-z0-9_:-]*>", " ", s)
    s = re.sub(r"@[A-Za-z][A-Za-z0-9_:-]*", " ", s)
    return s


def _is_substantial_paragraph_for_break_check(block: Any) -> bool:
    """Return True iff `[P]` block is non-statement prose/proof substantial enough for break checks."""
    if block.kind != "P" or bool(block.metadata.get("in_statement", False)):
        return False
    prose = _extract_plain_prose_for_counting(block.text)
    if "word_count" in block.metadata:
        word_count = int(block.metadata.get("word_count", 0))
    else:
        word_count = len(_PROSE_WORD_RE.findall(prose))
    if word_count >= _MISSING_BREAK_MIN_WORDS:
        return True
    segments = [
        seg
        for seg in _SENTENCE_END_RE.split(prose)
        if len(_PROSE_WORD_RE.findall(seg)) >= 2
    ]
    return len(segments) >= _MISSING_BREAK_MIN_SENTENCES


def _has_preceding_mergeable_block(doc: ParsedDocument, block: Any) -> bool:
    """Return True iff `block` (`[P]`) immediately follows a `[P]`, `[E]`, or equation-bearing `[V]`
    in the same scope—never right after a heading `[S]`, theorem/proof `[B]`, or `#figure`/`#flowbox`.
    """
    if block.kind != "P":
        return False
    in_proof = bool(block.metadata.get("in_proof", False))
    parent_bid = block.metadata.get("parent_block_id")

    candidates: list[Any] = []
    for other in doc.blocks:
        if other.block_id == block.block_id:
            continue
        if other.kind in ("S", "R"):
            continue
        if other.line_end >= block.line_start:
            continue
        if in_proof:
            if not bool(other.metadata.get("in_proof", False)):
                continue
            if parent_bid is not None and other.metadata.get("parent_block_id") != parent_bid:
                continue
            candidates.append(other)
        else:
            if other.subsection_id != block.subsection_id:
                continue
            if bool(other.metadata.get("in_proof", False)) or bool(
                other.metadata.get("in_statement", False)
            ):
                continue
            candidates.append(other)

    if not candidates:
        return False

    # Prefer the block ending closest to `block.line_start` (breaking ties by larger outer span).
    prev_blk = max(
        candidates,
        key=lambda b: (
            b.line_end,
            1 if b.kind in ("B", "V") else 0,
            b.line_end - b.line_start,
        ),
    )
    if prev_blk.kind in ("P", "E"):
        return True
    if prev_blk.kind == "V":
        vkind = str(prev_blk.metadata.get("visual_kind") or "")
        return vkind in ("mannot-scope", "local-scope-annotations")
    return False


def build_questions(
    doc: ParsedDocument,
    include_multimodal: bool = False,
) -> list[QuestionSpec]:
    """Build all block-bound Decisions API QuestionSpecs for a ParsedDocument.

    Parameters
    ----------
    doc:
        Parsed Typst document containing tagged blocks and resolved references.
    include_multimodal:
        When True (e.g. ``document-check`` with rendered PDF/PNG pages), includes
        ``multimodal_only`` templates such as ``V_rendered_legibility`` on both
        ``[V]`` visual blocks and ``[S]`` subsection blocks (so subsections with
        zero ``[V]`` blocks are still checked for display-equation margin overflow,
        tag collision, and dark-theme contrast).
    """
    if doc.mode == "reader-check":
        return build_reader_questions(doc)

    is_doc_mode = doc.mode == "document-check"
    legibility_tpl = TEMPLATES_BY_ID["V_rendered_legibility"]

    questions: list[QuestionSpec] = []
    seen_keys: set[str] = set()
    seen_ref_block_ids: set[str] = set()
    proof_para_counts: dict[str, int] = {}
    for b in doc.blocks:
        if b.kind == "P" and bool(b.metadata.get("in_proof", False)):
            pbid = b.metadata.get("parent_block_id")
            if isinstance(pbid, str) and pbid:
                proof_para_counts[pbid] = proof_para_counts.get(pbid, 0) + 1

    for block in doc.blocks:
        if block.kind == "R":
            seen_ref_block_ids.add(block.block_id)
        is_formal_stmt_para = block.kind == "P" and bool(
            block.metadata.get("in_statement", False)
        )
        is_in_proof_para = block.kind == "P" and bool(
            block.metadata.get("in_proof", False)
        )
        is_tiny_glue_para = (
            block.kind == "P"
            and "word_count" in block.metadata
            and int(block.metadata.get("word_count", 99)) < 4
        )
        has_sufficient_prose_for_justification = (
            block.kind == "P"
            and not is_formal_stmt_para
            and not is_tiny_glue_para
            and (
                int(block.metadata.get("word_count", 99)) >= 10
                if "word_count" in block.metadata
                else True
            )
        )
        has_footnote_in_para = block.kind == "P" and ("#footnote" in block.text)
        is_post_result_transition_para = (
            block.kind == "P"
            and bool(block.metadata.get("after_theorem_or_proof", False))
            and not is_in_proof_para
            and not is_formal_stmt_para
            and not is_tiny_glue_para
        )
        is_after_ptab = block.kind == "P" and bool(
            block.metadata.get("after_paragraph_tab", False)
        )
        is_substantial_para = (
            block.kind == "P" and _is_substantial_paragraph_for_break_check(block)
        )
        can_be_spurious_ptab = (
            is_after_ptab
            and not is_formal_stmt_para
            and not is_substantial_para
            and _has_preceding_mergeable_block(doc, block)
        )
        for tpl in TEMPLATES_BY_GROUP.get(block.kind, ()):
            if tpl.multimodal_only and not include_multimodal:
                continue
            if tpl.document_only and not is_doc_mode:
                continue
            if (
                tpl.template_id == "B_definition_rationale"
                and str(block.metadata.get("block_type") or "") != "definition"
            ):
                continue
            if (
                tpl.template_id == "B_proof_arc_coherence"
                and proof_para_counts.get(block.block_id, 0) < 3
            ):
                continue
            if (is_formal_stmt_para or is_tiny_glue_para) and tpl.template_id in (
                "P_missing_state_gap",
                "P_repeated_tool_no_contrast",
                "P_voice_clarity",
                "P_register_shorthand",
            ):
                continue
            if (
                tpl.template_id == "P_missing_justification"
                and not has_sufficient_prose_for_justification
            ):
                continue
            if (
                tpl.template_id == "P_footnote_spam"
                and not has_footnote_in_para
            ):
                continue
            if (
                tpl.template_id == "P_transition_motivation"
                and not is_post_result_transition_para
            ):
                continue
            if (
                tpl.template_id == "P_missing_paragraph_break"
                and not is_substantial_para
            ):
                continue
            if (
                tpl.template_id == "P_spurious_paragraph_break"
                and not can_be_spurious_ptab
            ):
                continue
            spec = tpl.instantiate(block.block_id)
            if spec.key not in seen_keys:
                seen_keys.add(spec.key)
                questions.append(spec)

        # In multimodal mode, also evaluate rendered layout/margin/dark-theme
        # legibility on every subsection [S_i] even when it has zero [V_i] blocks.
        if include_multimodal and block.kind == "S":
            s_leg_spec = legibility_tpl.instantiate(
                block.block_id, group_override="S"
            )
            if s_leg_spec.key not in seen_keys:
                seen_keys.add(s_leg_spec.key)
                questions.append(s_leg_spec)

    # Also emit Group 5 reference questions for any ResolvedReference not
    # mirrored as a BlockSpan(kind="R") in doc.blocks.
    for ref in doc.references:
        if ref.block_id in seen_ref_block_ids:
            continue
        seen_ref_block_ids.add(ref.block_id)
        for tpl in TEMPLATES_BY_GROUP["R"]:
            if tpl.multimodal_only and not include_multimodal:
                continue
            if tpl.document_only and not is_doc_mode:
                continue
            spec = tpl.instantiate(ref.block_id)
            if spec.key not in seen_keys:
                seen_keys.add(spec.key)
                questions.append(spec)

    return questions


def chunk_questions(
    questions: list[QuestionSpec],
    max_per_request: int = DEFAULT_BATCH_SIZE,
) -> list[list[QuestionSpec]]:
    """Split QuestionSpecs into Decisions API batches without exceeding the limit.

    Keeps questions belonging to the same ``block_id`` together in the same batch
    whenever a single block's questions fit within ``max_per_request``.
    """
    if max_per_request < 1 or max_per_request > MAX_API_QUESTIONS_PER_REQUEST:
        raise ValueError(
            f"max_per_request must be between 1 and {MAX_API_QUESTIONS_PER_REQUEST}, "
            f"got {max_per_request}"
        )
    if not questions:
        return []

    # Group contiguous/same block_id questions while preserving first-seen order.
    block_groups: dict[str, list[QuestionSpec]] = {}
    for q in questions:
        block_groups.setdefault(q.block_id, []).append(q)

    batches: list[list[QuestionSpec]] = []
    current_batch: list[QuestionSpec] = []

    for group_items in block_groups.values():
        if len(group_items) > max_per_request:
            # Rare fallback: flush current batch and slice the oversized block group.
            if current_batch:
                batches.append(current_batch)
                current_batch = []
            for idx in range(0, len(group_items), max_per_request):
                batches.append(group_items[idx : idx + max_per_request])
            continue

        if current_batch and len(current_batch) + len(group_items) > max_per_request:
            batches.append(current_batch)
            current_batch = []
        current_batch.extend(group_items)

    if current_batch:
        batches.append(current_batch)

    return batches


def to_api_questions(questions: list[QuestionSpec]) -> dict[str, dict[str, Any]]:
    """Serialize QuestionSpecs into the exact dict payload for `client.decisions.create`."""
    if len(questions) > MAX_API_QUESTIONS_PER_REQUEST:
        raise ValueError(
            f"Batch has {len(questions)} questions, exceeding API limit of "
            f"{MAX_API_QUESTIONS_PER_REQUEST}. Use chunk_questions() first."
        )

    payload: dict[str, dict[str, Any]] = {}
    for q in questions:
        if not QUESTION_KEY_PATTERN.fullmatch(q.key):
            raise ValueError(f"Question key violates API regex [A-Za-z0-9_-]{{1,64}}: {q.key!r}")
        if q.key in payload:
            raise ValueError(f"Duplicate question key in batch: {q.key!r}")

        entry: dict[str, Any] = {
            "type": q.qtype,
            "instructions": q.instructions,
        }
        if q.qtype == "noul":
            if q.criteria is not None:
                if not isinstance(q.criteria, dict):
                    raise TypeError(f"noul criteria must be dict, got {type(q.criteria)}")
                entry["criteria"] = {
                    k: v
                    for k, v in q.criteria.items()
                    if k in ("true_description", "false_description")
                }
        elif q.qtype == "choice":
            if not isinstance(q.criteria, dict) or not q.criteria:
                raise TypeError(f"choice question {q.key!r} requires non-empty dict criteria")
            # Decisions API best practice: alphabetical key ordering for choice criteria.
            entry["criteria"] = dict(sorted(q.criteria.items()))
        elif q.qtype == "score":
            if not isinstance(q.criteria, list) or len(q.criteria) < 2:
                raise TypeError(f"score question {q.key!r} requires list criteria of len >= 2")
            entry["criteria"] = list(q.criteria)
        else:
            raise ValueError(f"Unsupported question type: {q.qtype!r}")

        payload[q.key] = entry
    return payload


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "MAX_API_QUESTIONS_PER_REQUEST",
    "QUESTION_KEY_PATTERN",
    "QUESTION_TEMPLATES",
    "READER_CHECK_TEMPLATE_IDS",
    "ROUTER_CONDITIONS",
    "TEMPLATES_BY_GROUP",
    "TEMPLATES_BY_ID",
    "TIER1_TEMPLATE_IDS",
    "QuestionTemplate",
    "build_questions",
    "build_reader_questions",
    "chunk_questions",
    "make_question_key",
    "to_api_questions",
]
