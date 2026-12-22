"""The groomer: tidies the household's data in the background.

Each task module registers the undo/accept handlers for its log kinds when it
is imported. This package imports every task module, so the handlers are in
place as soon as anything imports the package, the log router included.
"""

from app.services.groomer import entries, equivalents, ingredients, inventory  # noqa: F401
