== Broken Typst Fixture

=== Broken Subsection

We introduce an unclosed theorem block and broken math delimiter so Engine 1 (`typst-lint check-authoring`) fails fast with zero Gemini API calls.

#theorem(title: "Unclosed block")[
  For every $u in H^(s)(RR^(n))$, we have
  $ norm(u)_(H^(s)) = norm(Lambda^(s) u)_(L^(2)
