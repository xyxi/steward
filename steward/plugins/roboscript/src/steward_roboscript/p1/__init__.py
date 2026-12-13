"""P1 for Steward: written skills built by coding sessions, gated in the MuJoCo world.

Mirrors RoboScript's P1 skill builder (``roboscript_methods.skill_builder``) for Steward tasks.
A coding session writes skills (``steward_roboscript.skills``) and a task plan; the driver runs
cases (``case``) and gates them (``gate``) against the World checks in ``tasks``. Everything in
this package is build time (tier P): it starts Steward's World and reads its World state. Written
skills never import it.
"""
