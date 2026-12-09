---
name: math-writing-and-logic
description: "Use when drafting, explaining, structuring, or reviewing mathematical exposition, proofs, notes, and logical deductions, especially in the author's Typst projects. Preserve the author's motivation-first, collaborative style and make important deductions reconstructible, while adapting detail and visual annotation to the mathematical task."
---

# Mathematical Exposition and Logical Development

Write mathematics in the author's exploratory, motivation-first voice without copying errors, awkward grammar, or accidental habits from existing notes. Preserve the reasoning pattern behind the style rather than forcing every section into one template.

## Priorities

Apply these priorities in order:

1. Mathematical correctness.
2. A logical path the intended reader can reconstruct.
3. The author's pedagogical voice and terminology.
4. Typst layout and visual emphasis.

If a stylistic preference conflicts with correctness or clarity, keep the mathematics correct and explain the point plainly.

## Mathematical Reliability

Before polishing the exposition, verify the argument itself.

- State the hypotheses needed by each definition, identity, or theorem.
- Distinguish assumptions, target conditions, definitions, candidate constructions, and verified conclusions. Choosing a construction to satisfy a condition does not establish that it does; identify and discharge the remaining verification.
- Track the kind of every object: scalar, vector, covector, tensor, operator, section, or set.
- Check that both sides of an equality have compatible types and dimensions.
- Check free indices, dummy indices, signs, domains, boundary conditions, and regularity assumptions.
- Distinguish coordinate formulas from coordinate-independent statements.
- Mark heuristic or geometric intuition as intuition; do not silently use it as proof.
- Do not invent a dilemma, necessity claim, or failed approach merely to create a narrative.
- When an existing note contains a doubtful claim, correct it or flag it instead of imitating it.

## Discovery-Based Exposition

For a new central concept, normally develop a discovery arc:

1. **Motivation or familiar baseline:** begin with a simple case, geometric question, physical model, or previously known result.
2. **Real bottleneck:** identify the precise limitation that motivates a new construction.
3. **Construction:** build the new object and explain why each ingredient is present.
4. **Rigorous formulation:** state the definition, proposition, lemma, or theorem.
5. **Derivation or proof:** make the important logical steps explicit.
6. **Interpretation:** explain what the result means geometrically, physically, or analytically.

This is a default strategy, not a mandatory six-part template. Omit, merge, or reorder stages when the reader already has the motivation, when a result is routine, or when another order makes the argument clearer. Do not manufacture a Euclidean baseline or a failed naive method when neither is mathematically useful.

For short lemmas, recalled results, computations, and reference material, begin directly from the local purpose. A citation or a brief proof is acceptable when reproducing a full proof would distract from the current argument.

### No Motivation-by-Assertion, Bridge Premises, and Definition Rationale

- **Never substitute convention assertions for mathematical motivation:** avoid hollow declarations such as *"the natural next step is to identify…,"* *"it is standard to ask…,"* or *"as usual, we now study…"* after a concluded theorem or proof. A transition or motivating question must grow directly out of a concrete unresolved limitation, missing invariant, or structural tension in what was just established.
- **State bridge premises before or inside motivating questions:** whenever a transition question introduces a new ambient category or framework (such as distributions, dual spaces, or boundary traces) immediately after establishing a property on a space $X$, state the connecting embedding, density, or pairing fact *before* posing the question rather than compressing two conceptual leaps into one sentence.
- **Motivate nontrivial candidate objects before displaying them (outside proofs too):** after posing a motivating question in expository prose, do not immediately drop a nontrivial candidate space, pairing, or operator formula as a spoiler; state the constraint, symmetry, or cancellation that leads to that candidate first.
- **Motivate nontrivial definition ingredients:** when a `#definition` adopts a nontrivial ambient space, a generalized operator, or a specialized weight/norm in place of a simpler naive candidate, explain immediately before or right after the definition why the simpler candidate breaks down.
- **Maintain a visible multi-paragraph proof arc (`>= 3` proof paragraphs):** when a `#proof[...]` spans three or more paragraphs, local clarity inside each paragraph is not enough—(i) motivate any multi-paragraph auxiliary construction upfront from the constraint the target condition imposes (working backwards to show *why* the desired object must lie in a given subspace or family, rather than announcing a stiff procedural recipe or spoiling the final closed-form formula upfront), (ii) open each subsequent `#paragraph_tab` paragraph by naturally carrying the prior paragraph's output toward that target subspace/goal, and (iii) separate distinct remaining claims (such as norm equality or linearity properties) into their own `#paragraph_tab` paragraph once the main construction finishes.

### Sustained Granularity Across Long Sections

Adapting detail to routine steps is never license for **tail collapse**—starting a section with rich motivation and full proofs, then compressing later subsections into bare stacks of `#proposition` blocks and 5–10 line proof sketches to save length. Maintain the same pedagogical density from the first subsection to the last: motivate why each new object or proposition appears from the preceding discussion, keep candidate construction separate from verification, and preserve reconstructible proof granularity throughout.

### Pre-Draft Structural Blueprint (Internal Scaffolding Only)

Before drafting a new major transition, a `#paragraph_tab` sub-proof inside a multi-claim `#proof[...]`, or an unclear multi-condition proof, work out a 4-element logical skeleton **internally**—apply it selectively to **(a) major transitions and `#paragraph_tab` sub-proofs after an earlier result is concluded** and **(b) proofs verifying two or more independent axioms or conditions**:

1. **Given State:** what has already been established immediately above.
2. **Structural Gap & Strategy Roadmap ("Why aren't we done yet, and what path bridges it?"):** the exact missing requirement preventing the target structure from already holding, together with the transfer/round-trip path and subgoals (e.g., transferring a Cauchy sequence from $H^s$ to $L^2$ to obtain a candidate limit in $H^s$, then proving $H^s$-norm convergence). Weave both naturally into the opening sentence rather than opening with a bare announcement (*"Next, we verify completeness. Let $(u_m)$ be Cauchy..."*).
3. **Construction:** the candidate object or formula introduced to close the gap.
4. **Verification Map & Tool-Role Contrast:** when verifying two or more axioms or sub-conditions, map each sub-goal to the prior property that guarantees it; when reusing the same theorem, operator, or identity in two distinct or opposite roles (e.g., an isometry forward $H^s \to L^2$ vs. backward $L^2 \to H^s$), plan the explicit contrast between those roles.

**Never render this scaffolding as bullet/numbered lists, slide tables, or mechanical labels (`"Given:"`, `"Gap:"`, `"Check 1:"`) inside `.typ` prose or `#proof[...]`.** Express the structure strictly through continuous prose, `#paragraph_tab` breaks, natural transitions (`First`, `Next`, `Finally`), and separate displayed equations (`+` lists remain reserved only for multi-clause `#definition` items).

## Structural Guidance for Derivations

For a multi-stage derivation, first identify the starting expression, the desired form, and the main transformations connecting them. Group the calculation by mathematical purpose rather than merely following the order in which the algebra was performed. A sequence of locally justified equations should also reveal the overall strategy.

- State which property enables each major transformation and what that transformation achieves. For example, periodicity can collect an integral over the real line into one period; odd symmetry can then reduce it to the original interval. Organize the substitutions under these two purposes.
- Introduce an intermediate object when it captures meaningful structure or separates distinct operations. A periodized kernel can make periodization and reflection separately visible; avoid new names that only abbreviate incidental expressions. Explain the object's role when introducing it.
- If previewing an identity before proving it, identify it as the relation to be derived. Define its notation and retain the calculations and hypotheses needed to establish it.
- **Replace post-equation spatial deixis with in-place annotations or named symbols.** Do not follow a display equation with positional pointing prose—such as *“the first term on the right-hand side accounts for …,”* *“the middle integral uses …,”* or *“the two terms in the second derivative come from …”*—which forces the reader's eyes to jump back and forth to locate terms. Instead, attach in-place `mannot` annotations (`mark` / `markub` with `#annot` or scoped `(s.annot)(...)`) directly to the terms inside the equation, or introduce a meaningful intermediate symbol directly in the formula.
- After a major transformation, explain the structural change when it is not already evident: what dependence disappeared or moved, what structure became visible, and which assumption made this possible. Avoid merely reading the equation back in words.
- When revising an explanation that became clear in conversation, carry the successful conceptual organization into the equation sequence itself, rather than only appending prose to the existing calculation.

Use this guidance proportionally. A short, transparent calculation does not need a separate roadmap or recap. Equation-centered exposition can remain compact through meaningful intermediate objects, grouped equations, and brief explanations at conceptual transitions.

## Logical Granularity

“Zero gap” means that the reader should not need to invent a mathematically important step. It does not mean displaying every mechanical operation.

Check both the validity of each inference (why this step follows) and the direction of the argument (why this transformation is useful for the goal).

Expand a step when it involves one or more of the following:

- a new idea or proof strategy;
- a change of representation;
- a nontrivial identity or theorem;
- an index relabeling that affects interpretation;
- a sign, orientation, boundary, or cancellation issue;
- a type conversion such as vector to covector;
- a point where the intended reader is likely to ask why the step is valid.

Compress familiar algebra, repeated applications of the same rule, and calculations already established nearby. When compressing, name the rule and show enough intermediate structure for the reader to recover the omitted work. Keep this granularity steady across the entire document; do not drop into unmotivated textbook proof sketches in later subsections.

Before a non-obvious maneuver—including a concise one-line operator, isomorphism, or isometry transfer equation—state its purpose in terms of the active subgoal rather than announcing only the mechanical operation. “Now we substitute” or “By linearity and the isometry identity, we have…” announces an operation; “We translate each copy to the same interval so that periodicity applies” or “To transfer the Cauchy condition from $H^s$ into $L^2$, where completeness is already known, we use…” explains the choice. When the same theorem, operator, or identity is applied twice in one paragraph for distinct or opposite jobs (such as using an isometry forward $H^s \to L^2$ to transport a Cauchy sequence and later backward $L^2 \to H^s$ to pull $L^2$ convergence back into the $H^s$ norm), state the new purpose and explicitly contrast the two roles. Useful patterns include:

- “To prove this, we first …”
- “The difficulty is that …”
- “We rewrite the expression because …”
- “This reduces the problem to …”

Do not turn purpose-before-operation into formulaic staccato signposting: never stack three or more sentence-opening *“To `<verb>`…”* clauses inside a single paragraph (`L_formulaic_purpose_staccato`). When a proof paragraph spans multiple sub-stages, break between stages with `#paragraph_tab` and vary natural causal connectors (*“Because …”*, *“Substituting … gives …”*, *“Hence …”*).

## Voice and Language

### Collaborative Explorer

Write as a research partner walking beside the reader. Use `we` and `let's` naturally:

- “Now, let's compute …”
- “We already know that …”
- “Let's ask what changes when …”

Use targeted questions to open a genuine next step, not as filler. Answer each question soon after asking it.

### Plain but Precise English

Prefer short, active, concrete sentences. Avoid literary or archaic wording when an ordinary word is equally accurate. Keep standard mathematical terminology even when it is advanced; simple language must not weaken technical precision.

Preserve the function of characteristic transitions, but rewrite them in natural English. For example:

- use “Considering this …” rather than “As considering …”;
- use “Combining the two equations …” rather than “As adding …”;
- use “In simpler terms …” rather than forcing one fixed phrase everywhere.

Do not copy grammatical errors from source notes as stylistic features.

### Formula Over Verbal Algebra

When an algebraic manipulation, factorization, reciprocal-factor insertion, inequality chain, combinatorial coefficient bound, or substitution effect fits clearly in one or two lines of mathematics, write the displayed symbolic identity rather than narrating it in prose. Sprinkling scattered inline math fragments into a long prose sentence (while leaving the actual factored equality `$X = Y$` unwritten) is still verbal algebra; reserve prose for purpose, structure, and interpretation, and let concise display formulas carry the algebra.

### Terminology Consistency & Project Register

Lock onto one canonical term for each mathematical object or role once it is introduced (for example, *Sobolev weight*, *Fourier multiplier*, or *periodized kernel*) and keep it throughout the discussion. Do not drift across unannounced figurative synonyms (such as alternating between *weight*, *base*, *multiplier*, and *factor* for the same object). In particular, distinguish `contraction`, `matrix trace`, and `Riemannian trace`, and use `dummy index` and `free index` precisely.

Consistency does not forbid explaining aliases. When literature uses several names or notations, state their relationship once, select one canonical term, and continue consistently.

Respect `<repo_root>/rules/lexicon.yaml` when present. Avoid unintroduced seminar slang, colloquial domain shorthand, or cross-subfield metaphors (such as *"on the Fourier side,"* *"by standard yoga,"* *"morally speaking,"* ungrounded *"Fourier mode,"* or metaphorical *"pull back"* outside geometric pullback) when the document uses explicit analytical phrasing (such as *"under the Fourier transform"* or *"in the frequency variable"*).

### Intuition and Metaphor

Use concrete geometric or physical metaphors when they reveal mathematical structure—such as tensors “taking vector inputs,” basis vectors “twisting,” or an ant viewing a geodesic intrinsically. Mark heuristic metaphors explicitly as intuition, pair them immediately with the exact mathematical correspondence, and never let a metaphor assert more than the formal statement.

Inside proofs and formal property statements, do not rely on vague colloquial adjectives or verbs (such as *“harmless,”* *“absorbs,”* *“kills,”* or *“tames”*) in place of precise mathematical predicates. State the actual bound, cancellation, regularity condition, or operator estimate.

## Derivations in Typst

The following rules apply when writing in a compatible Typst project. For plain-text explanations or other projects, preserve the mathematical and narrative principles without assuming these macros exist.

### Project Syntax Invariants

All deterministic Typst syntax, spacing, macro-call, and authoring-structure rules—parenthesized scripts (`$X^(i)$`), `#paragraph_tab` blank-line/placement/capitalization rules, `#proof[...]` trailing spacing and list-free prose (`authoring.no-list-in-proof`), absence of mechanical blueprint labels (`authoring.no-scaffolding-label`), citation/semicolon-free block `title:` arguments (`authoring.clean-block-title`), `#dots_space #footnote` vs. prose footnote spacing, `(s.tag)`/`(s.ref)`/`#project-ref("...", <label>)` call syntax, and keeping mathematics outside `#highlight[...]` / `#highlighted[...]` (`pde.text-only-highlight`)—are owned by `my-typst-style` and enforced deterministically by `typst-linter`. This guide governs mathematical reliability, pedagogical structure, cognitive ergonomics, and visual clarity:

- Use `==` for sections and `===` for key topics. Avoid deeper heading nesting unless the existing project requires it.
- Choose `#definition`, `#proposition`, `#lemma`, `#theorem`, `#proof`, `#note`, and `#emphasis` according to their mathematical roles in the project.
- Reserve `#highlight[...]` / `#highlighted[...]` strictly for short plain-text prose phrases that deserve emphasis; keep both inline and display mathematics unwrapped outside highlights.

### Justifications

Attach a justification near a derivation step when the reason is not clear from the surrounding text, using a right-edge equation footnote (`#dots_space #footnote[...]`) when a concise source or rule note helps the reader.

Do not add a footnote to every line. Prefer one explanation in the main text when it governs several consecutive lines. Use citations for borrowed theorems or conventions, not for elementary algebra that is already visible.

### Visual Emphasis

Balance visual aids across three requirements—include them where spatial or structural complexity demands them, omit trivial decorations, and guarantee unambiguous 1:1 semantic correspondence:

- **Include diagrams where formulas alone impose high spatial load:** use `#figure` (CeTZ or Fletcher) or `#flowbox[...]` when a subsection reasons through nontrivial spatial reflections, boundary geometry, hyperplane restrictions (such as trace maps), domain decompositions, or multi-regime parameter splits that are hard to picture from equations alone. Purely algebraic subsections do not need artificial figures.
- **Use in-place equation visual devices selectively:** attach `mannot` (`mark` / `markub` with `#annot` or scoped `(s.annot)(...)`) for operator scope, index movement, geometric correspondence, or term roles that would otherwise require post-equation spatial-deixis prose; use paired colors when distant terms cancel and color materially reduces search effort; use ordinary aligned equations when the sequence is already clear.
- **Omit trivial decorations:** do not annotate elementary algebra (such as $2ab = ab + ba$), draw bare coordinate axes, or pile on boxes, colors, and arrows for routine steps—visual clutter hides the real mathematical structure.
- **Guarantee 1:1 semantic correspondence:** every line, arrow, region, color, marker, and label in a diagram or annotation must correspond unambiguously 1:1 to a specific mathematical object or relation. Label elements directly or state their meaning explicitly in the caption so no visual cue can be misread.

### Scoped Annotations

When designing `mannot` (`mark` / `markub` with `#annot`), `local-scope-annotations`, and CeTZ overlays (following `my-typst-style` and `typst-linter` for scoped API syntax and display-inside placement):

- prefer relative positions and small offsets to large absolute offsets, reflowing long annotation labels before shifting them far from their targets;
- verify rendered legibility in both light and dark themes: keep equations, equation numbers, arrows, and prose free of overlaps, margin overflows, and awkward page-break splits.

## Statements, Proofs, and References

- Use `#definition[...]` for objects introduced in the document.
- Use theorem-like blocks (`#definition`, `#proposition`, `#lemma`, `#theorem`, `#note`) for mathematical statements, keeping `title:` to a concise mathematical noun-phrase name of the object or result (e.g., `"Heat kernel for a Dirichlet half-space"`, `"Trace theorem"`, `"Poisson summation formula: Gaussian form"`) and placing any textbook citation or source numbering in surrounding prose or a `#footnote[...]` (semicolons and source/page numbers inside `title:` are blocked by `typst-linter`).
- Use `#proof[...]` for a complete proof.
- If a result was already proved in a cited source or earlier section, state exactly what is being imported and why it applies here.
- Separate the statement, proof, and interpretation when combining them would blur their roles.

### Mentions that reconnect the reader to the mathematics

In the author's notes, prioritize the reader's ability to identify the earlier
formula or construction over recall of its conventional name. Keep standard
names available, but do not rely on a name such as “Gaussian kernel” alone when
the reader must recover which object it denotes. Use the document's local and
global references actively; the existing tagging system is sufficient.

- When returning to an object after intervening discussion, changing viewpoints,
  or working with several similar objects, pair its symbol with a reference to
  its definition or construction. Add its role when that distinguishes it from
  nearby objects, such as the whole-space kernel versus the boundary kernel.
- When using an earlier result, mention the supporting equation or statement
  and state the particular property being used and why it applies here. Read
  the target: a suggestive tag name or a nearby formula is not evidence that it
  supports the claim. Include a short deduction when the cited definition only
  implies the required property.
- If following a reference would interrupt the argument, restate just the
  needed formula or property beside the reference. This should let the reader
  continue locally while retaining a route back to its justification.
- Give an established property its own tag when later steps will reuse it or
  its derivation is substantial. Prefer that precise target when using the
  property. Reuse existing suitable tags; do not tag every elementary equality.
- When a property passes from one object to another, expose the connecting
  construction. For example, explain how evenness of a kernel gives evenness
  of its periodization through the defining sum and index relabeling; do not
  leave that transfer hidden behind “by Gaussian symmetry.”

Place mentions where they resolve identification or logical dependence, rather
than repeating the same reference at every occurrence of a symbol. A short,
uninterrupted calculation with an unambiguous nearby definition can use the
symbol alone. Never leave vague verbal back-references—such as *“from the first
subsection,”* *“at the end of the previous subsection,”* *“used earlier,”*
*“in the … proof,”* *“shown above,”* or ungrounded framing such as *“in PDE
regularity arguments”*—without pairing them with an explicit `@label`,
`#(s.ref)("...")`, or `#project-ref(...)` link (adding `#(s.tag)("...")` to the
target equation or result if untagged), or grounding the context
self-containedly in the same paragraph. In conversation without document
reference APIs, use the available source link or briefly restate the relevant
formula.

## Final Review

Before finishing, check:

- Is the mathematics correct, well-typed, and supported by the stated assumptions?
- Can the intended reader reconstruct every important inference?
- Does the section sustain consistent motivation, candidate-vs-verification separation, and proof granularity from the first subsection to the last, without tail collapse into bare proposition stacks or compressed textbook sketches?
- Before a long calculation or `#paragraph_tab` sub-proof, can a sequential reader predict from the opening sentence what is still missing and what strategy/transfer path (and subgoals) bridges it, and in proofs of three or more paragraphs, is the global proof arc clear (upfront strategy before multi-paragraph auxiliary constructions, inter-paragraph signposting from prior outputs, and clean paragraph separation of trailing claims)?
- Are the reasons for choosing each equation or theorem/operator application (including one-line operator transfers) stated before the operation itself, and whenever the same tool or identity is reused in a distinct or opposite role, is the contrast between its two roles explicit?
- Have post-equation positional pointers (*“the first term on the right…”*, *“the middle integral…”*) been replaced with in-place `mannot` annotations (`mark` / `markub` + `#annot`) or meaningful intermediate symbols?
- Are 1–2 line algebraic manipulations, inequality chains, coefficient bounds, and substitution effects shown symbolically rather than narrated in verbal algebra prose?
- Can the reader distinguish what was given, what was constructed, and what was verified?
- Is the level of detail proportional to the novelty and difficulty of the step, avoiding both logical gaps and trivial-algebra bloat?
- Does each paragraph explain why the next object or calculation appears?
- Are intuition and proof clearly distinguished, with no vague colloquial predicates (*“harmless,”* *“absorbs,”* *“kills,”* *“tames”*) standing in for exact mathematical statements?
- Is each mathematical object locked to one canonical term throughout without unannounced synonym drift, while still documenting standard aliases once and respecting `<repo_root>/rules/lexicon.yaml` (free of unintroduced seminar slang such as *"on the Fourier side"* or *"by standard yoga"*)?
- Do post-result transitions and motivating questions avoid hollow convention assertions (*"the natural next step is..."*), state concrete unresolved limitations, and supply any intermediate bridge premise before introducing a new category, and do nontrivial `#definition` blocks explain why simpler naive candidates fail?
- At returns and transitions, can the reader identify the object and the property being used without recalling its conventional name, do all mentions point to actual supporting definitions or results, and have all vague verbal back-references (*“previous subsection,”* *“first subsection,”* *“shown above,”* *“used earlier,”* *“in the … proof”*) been replaced by explicit `@label`, `#(s.ref)("...")`, or `#project-ref(...)` links (or self-contained grounding)?
- Does every `#definition`, `#proposition`, `#lemma`, `#theorem`, and `#note` `title:` contain strictly the concise mathematical name of the object or result, with any textbook citations or source numbering moved into prose or a `#footnote[...]`?
- Is the English plain, natural, and grammatically sound?
- Are nontrivial geometric, reflection, boundary, or parameter-split structures supported by diagrams or flowboxes, are trivial decorations omitted, and does every visual element have an unambiguous 1:1 mathematical meaning?
- Are project-specific Typst syntax and macro conventions respected (consistent with `typst-linter`)?
- If the project can be compiled, does it compile cleanly and render legibly without overlaps in both light and dark themes?
