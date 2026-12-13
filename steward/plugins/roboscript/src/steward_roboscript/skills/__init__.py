"""Written skills: programs over the Ego API that the episode Hub offers as ``skill_call``.

A written skill is a directory named after the skill holding ``skill.py`` and, when the skill
reads scene labels, ``labels.json`` (a flat map of roles to strings). It runs at tier D:
it sees only ``api.EgoApi``, never the World, and it imports only what ``check.ALLOWED`` lists.
``loader.load_skills`` checks and loads skill directories; ``loader.import_skill_module`` is the
one way a module is executed. ``hub.skills.StewardSkills`` serves the loaded skills.
"""
