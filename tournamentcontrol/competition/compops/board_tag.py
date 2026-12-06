"""
``{% board %}`` ... ``{% endboard %}``: a part of a scoreboard or overlay
template written in the admin that the live updates replace.

The tag wraps what is between it in the element the updates look for, and
keeps a copy of what it rendered, so that an update can send the boards alone
(see ``scoreboard.render_custom``). ``{% board "bar" %}`` names the element,
so a template can have several, such as an overlay's score bar and its title
at opposite ends of the frame; the name is the element's ``id``, and a board
with no name is ``board``. It is a built-in of the engine such a template is
rendered by, and of no other.
"""

import re

from django import template
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _

register = template.Library()

#: The context variable that holds a list for the tag to leave the board it
#: rendered in. Django keeps nothing else of a render once it is over.
RENDERED = "compops_scoreboard_board"


#: What a board's name may be: a word that is a good ``id``.
NAME = re.compile(r"^[A-Za-z][\w-]*$")


class BoardNode(template.Node):
    def __init__(self, nodelist, name="board"):
        self.nodelist = nodelist
        self.name = name

    def render(self, context):
        kept = context.get(RENDERED)
        # ``data-template`` says which template drew the board, so the page
        # loads again when another takes over. The first board is also asked
        # for again every 20 seconds, with the others, so the page moves to
        # the next match by itself.
        poll = (
            format_html(
                " data-on-interval__duration.20s=\"@get('{}')\"",
                context.get("board_url", ""),
            )
            if not kept
            else ""
        )
        board = format_html(
            '<div id="{}" data-template="{}"{}>{}</div>',
            self.name,
            context.get("template_key", ""),
            poll,
            mark_safe(self.nodelist.render(context)),
        )
        if kept is not None:
            kept.append(board)
        return board


@register.tag
def board(parser, token):
    bits = token.split_contents()
    if len(bits) > 2:
        raise template.TemplateSyntaxError(
            _("{% board %} takes one name at most, in quotes.")
        )
    name = "board"
    if len(bits) == 2:
        name = bits[1]
        if len(name) < 2 or name[0] != name[-1] or name[0] not in "\"'":
            raise template.TemplateSyntaxError(
                _('Put the name of a {% board %} in quotes: {% board "bar" %}.')
            )
        name = name[1:-1]
        if not NAME.match(name):
            raise template.TemplateSyntaxError(
                _(
                    "The name of a {%% board %%} starts with a letter and has only "
                    "letters, digits, - and _ (%(name)s)."
                )
                % {"name": name}
            )
    nodelist = parser.parse(("endboard",))
    parser.delete_first_token()
    return BoardNode(nodelist, name)
