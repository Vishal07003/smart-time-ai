from django.views.generic import TemplateView

from .mixins import StaffRequiredMixin


class StaffSettingsView(StaffRequiredMixin, TemplateView):
    """Dedicated Staff Settings & Security page (Email OTP password management)."""

    template_name = "staff/settings/settings.html"
