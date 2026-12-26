"""The omctl command line: registry, parsing, help, completion and result envelope.

Domain logic stays in the flat ``kit/lib/ce_*.py`` modules. Those paths are
fingerprinted by the agent-boundary acceptance record and classified by
``ce_install.ORCA_AFFECTING``, so they are deliberately not moved in here.
"""
