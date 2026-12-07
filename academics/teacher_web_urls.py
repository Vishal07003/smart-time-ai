from django.urls import path
from .teacher_web_views import TeacherMarksManageView, TeacherWebLoginView, TeacherWebLogoutView

app_name = "teacher_web"

urlpatterns = [
    path("login/", TeacherWebLoginView.as_view(), name="login"),
    path("logout/", TeacherWebLogoutView.as_view(), name="logout"),
    path("marks/", TeacherMarksManageView.as_view(), name="marks"),
]
