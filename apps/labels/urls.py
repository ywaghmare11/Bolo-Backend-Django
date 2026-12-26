from django.urls import path

from apps.labels.views import (
    LabelDetailView,
    LabelListCreateView,
    MyLabelsView,
    SharedLabelsView,
)

urlpatterns = [
    path("", LabelListCreateView.as_view(), name="label-list-create"),
    path("shared/", SharedLabelsView.as_view(), name="label-shared"),
    path("mine/", MyLabelsView.as_view(), name="label-mine"),
    path("<uuid:label_id>/", LabelDetailView.as_view(), name="label-detail"),
]
