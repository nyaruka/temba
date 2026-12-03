from django.urls import re_path

from .views import Activity, Home, MessageHistory, Today, Workspace, WorkspaceStats

urlpatterns = [
    re_path(r"^dashboard/$", Workspace.as_view(), {}, "dashboard.dashboard_workspace"),
    re_path(r"^dashboard/activity/$", Activity.as_view(), {}, "dashboard.dashboard_activity"),
    re_path(r"^dashboard/today/$", Today.as_view(), {}, "dashboard.dashboard_today"),
    re_path(r"^dashboard/home/$", Home.as_view(), {}, "dashboard.dashboard_home"),
    re_path(r"^dashboard/message_history/$", MessageHistory.as_view(), {}, "dashboard.dashboard_message_history"),
    re_path(r"^dashboard/workspace_stats/$", WorkspaceStats.as_view(), {}, "dashboard.dashboard_workspace_stats"),
]
