import os.path
from urllib.parse import urlunparse

from django.contrib import messages
from django.http import HttpResponseRedirect
from django.urls import path, reverse
from modelforms.forms import ModelForm

from touchtechnology.admin.branding import get_brand
from touchtechnology.admin.explorer import Explorer
from touchtechnology.admin.forms import AdminFormControlMixin
from touchtechnology.admin.shells import ShellTemplatesMixin
from touchtechnology.admin.sites import site as default_site
from touchtechnology.common.decorators import (
    never_cache_m,
    staff_login_required_m,
)
from touchtechnology.common.default_settings import SITEMAP_HTTPS_OPTION
from touchtechnology.common.forms.mixins import BootstrapFormControlMixin
from touchtechnology.common.sites import Application


class AdminComponentMixin(ShellTemplatesMixin):
    verbose_name = "ExampleComponent"
    visible = True
    #: The name of the component's icon in the admin's sprite (``None`` picks
    #: one from the component's ``app_name``).
    icon = None
    #: The ``Explorer`` that draws this component's part of the tree in the
    #: rail. The stock one follows the admin's nested URLs; a subclass may
    #: name relations, groupings and folders of its own.
    explorer_class = Explorer

    # While adding this new functionality, we'll start out with
    # AdminComponents being unprotected by default, even though we typically
    # protect by @staff_login_required_m it's not our intent, we're moving
    # towards the permission's and django-guardian.
    unprotected = True

    def __init__(self, app, name, app_name, *args, **kwargs):
        super().__init__(name=name, app_name=app_name, *args, **kwargs)
        self.app = app

    @property
    def current_app(self):
        return self.app

    #: The site this component is registered with (set by ``AdminSite.register``).
    admin_site = None

    @property
    def shell(self):
        """The shell the admin site this component belongs to wears."""
        site = self.admin_site
        return site.shell if site is not None else default_site.shell

    def admin_template(self, filename):
        return self.shell.template(filename)

    def _template_path(self, filename, *args):
        """
        For each place the component's pages may be, the same place without the
        shell (where a deployment overrides it) first and the shell's own next;
        the admin's own pages come last, neutral before the shell's.
        """
        yield from super()._template_path(filename, *args)
        yield os.path.join("touchtechnology/admin", filename)
        yield self.shell.template(filename)

    def site_redirect(self, request, admin=None):
        """
        Where the admin site sends a request it does not let through to this
        component, or ``None`` when it does. ``render`` asks for every page;
        a view that answers without rendering one asks for itself.

        If the site has HTTPS enabled, then we should ensure that this view
        is being served securely; otherwise we can carry on as normal.

        Ensure that the AdminComponent will redirect the user if it is deemed
        to be hidden for this tenant. Will have no impact on single-tenant
        installs.
        """
        if admin is None:
            admin = self.admin_site or default_site

        if hasattr(request, "tenant") and admin._hidden_component(self):
            messages.error(
                request,
                f'Attempt to access component "{self.verbose_name}" '
                "is not allowed for this tenant.",
            )
            return HttpResponseRedirect(reverse("admin:index"))

        if SITEMAP_HTTPS_OPTION and not request.is_secure():
            host = request.META.get("HTTP_HOST")
            path = request.META.get("PATH_INFO")
            redirect_to = urlunparse(("https", host, path, "", "", ""))
            return HttpResponseRedirect(redirect_to)

        return None

    @never_cache_m
    @staff_login_required_m
    def render(self, request, templates, context, *args, **kwargs):
        """
        Draw a page of the component, unless the admin site sends the request
        elsewhere (``site_redirect``).

        The admin site passes itself to each view of a component as ``admin``,
        and a view that does not hand it on to its context still gets the site
        the component is registered with.
        """
        admin = context.get("admin")
        if admin is None:
            admin = context["admin"] = self.admin_site or default_site

        redirect_response = self.site_redirect(request, admin)
        if redirect_response is not None:
            return redirect_response

        # Resolve the brand here so the shell is branded even when the
        # ``brand`` context processor has not been configured.
        if "brand" not in context:
            context["brand"] = get_brand(request)
        context.setdefault("shell", self.shell)
        context.setdefault("field_template", self.shell.field_template)

        return super().render(request, templates, context, *args, **kwargs)

    def explorer(self):
        """This component's ``Explorer``."""
        explorer = getattr(self, "_explorer", None)
        if explorer is None:
            explorer = self._explorer = self.explorer_class(self)
        return explorer

    def reverse(self, name, args=(), kwargs={}, prefix=None):
        if prefix is None:
            prefix = self.app
        return super().reverse(name, args, kwargs, prefix)

    def tasks(self, request):
        """
        The jobs this component offers on the admin's home page, most common
        first: an iterable of mappings with ``label``, ``url`` and optionally
        ``note`` (a line saying more), ``icon`` (a name in the admin's icon
        sprite) and ``priority`` (lower comes first; 50 when not given). By
        default, one job: the component itself, naming its sections.
        """
        sections = self.sections(request)
        if not sections:
            return ()
        return (
            {
                "label": self.verbose_name,
                "url": sections[0].url,
                "note": ", ".join(section.label for section in sections),
                "icon": getattr(self, "icon", None),
                "priority": 80,
            },
        )

    def sections(self, request):
        """
        The sections of this component's menu (``dropdowns``) that
        ``request.user`` is shown, in order: ``Explorer.sections`` filtered by
        ``Explorer.shown``, so that the menu, the rail, the jobs and a
        component's own pages agree on who sees a section.
        """
        explorer = self.explorer()
        return [
            section
            for section in explorer.sections()
            if explorer.shown(request, section)
        ]

    def dropdowns(self):
        """
        When implementing your component you should override this method if the
        component is used to manage a number of models or things. For example,
        a component dealing with Users & Groups should return an iterable of
        tuples:

            (name, path, optional icon name, optional permission)

        For example:

            [("Users", "/admin/auth/users/", "user"),
             ("Groups", "/admin/auth/groups/", "group")]

        A section that names a permission (``"content.view_file"``) is drawn,
        in the menu and the rail, only for a person who holds it. The view
        behind it still checks for itself.
        """
        return ()


class AdminComponent(AdminComponentMixin, Application):
    """
    If an AdminComponent does not share any common functionality with a
    front end application, it can just inherit from this for simplicity
    and backwards compatibility.
    """

    model_form_bases = (AdminFormControlMixin, ModelForm)

    def get_required_form_bases(self):
        """
        The bases a form must inherit: ``model_form_bases``, with the common
        ``BootstrapFormControlMixin`` accepted in place of the admin's own mixin
        (which subclasses it), so explicit forms on either satisfy the check.
        A component that overrides ``model_form_bases`` is checked against its
        own bases. Setting ``required_form_bases`` takes precedence.
        """
        if self.required_form_bases is not None:
            return self.required_form_bases
        return tuple(
            BootstrapFormControlMixin if base is AdminFormControlMixin else base
            for base in self.model_form_bases
        )

    def get_urls(self):
        urlpatterns = [
            path("", self.index, name="index"),
        ]
        return urlpatterns

    @property
    def namespace(self):
        """
        If we've subclassed another AdminComponent, chances are we want to
        overload existing templates. We should therefore keep the namespace
        of the oldest parent in the inheritance tree (that is a descendant
        of AdminComponent).
        """
        mro = self.__class__.__mro__
        i = mro.index(AdminComponent)
        return self._get_namespace(mro[i - 1])

    @property
    def template_base(self):
        """
        Our standard template directory for AdminComponent's will be 'admin'
        within the projects normally namespaced template directory.
        """
        return os.path.join(super().template_base, "admin")


class DashboardWidget:
    verbose_name = NotImplemented
    template = NotImplemented
    half = True

    @classmethod
    def show(cls):
        """
        Whether the widget has anything to show. The home page asks before it
        draws the widget (``AdminSite.dashboard``) and leaves it out when the
        answer is false. Asked of the class: the page instantiates only the
        widgets it draws.
        """
        return True

    def _get_context(self):
        raise NotImplementedError

    @property
    def context(self):
        return self._get_context()
