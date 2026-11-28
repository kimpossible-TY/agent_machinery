== Definition-Only Section

=== Sobolev Weight Setup

#paragraph_tab
To measure differentiability on the frequency side without losing low-frequency mass near $xi = 0$, we replace homogeneous powers $|xi|^(s)$ with the smooth inhomogeneous weight $(1 + |xi|^(2))^(s / 2)$.

#definition(title: "Inhomogeneous Sobolev weight")[
  For $s in RR$ and $xi in RR^(n)$, the *Sobolev weight* of order $s$ is defined by
  $
     chevron.l xi chevron.r^(s) := (1 + |xi|^(2))^(s / 2).
  $
]

Because $1 + |xi|^(2) >= 1$ everywhere on $RR^(n)$, the weight $chevron.l xi chevron.r^(s)$ is smooth and strictly positive for every real order $s$.
