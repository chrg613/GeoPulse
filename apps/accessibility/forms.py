"""Django Forms for the GeoPulse Accessibility app."""

from __future__ import annotations

from typing import Any

from django import forms
from django.core.exceptions import ValidationError

from apps.accessibility.models import AnalysisProfile, PopulationDataset
from apps.geography.models import StudyArea


class AnalysisProfileForm(forms.ModelForm):
    """ModelForm for creating and editing AnalysisProfile configurations."""

    # Explicit category weight fields for convenient template form rendering
    weight_parks = forms.FloatField(
        label="Parks Weight",
        initial=1.0,
        min_value=0.0,
        max_value=10.0,
        widget=forms.NumberInput(attrs={"class": "form-control", "step": "0.1"}),
    )
    weight_transit = forms.FloatField(
        label="Transit Weight",
        initial=1.0,
        min_value=0.0,
        max_value=10.0,
        widget=forms.NumberInput(attrs={"class": "form-control", "step": "0.1"}),
    )
    weight_education = forms.FloatField(
        label="Education Weight",
        initial=1.0,
        min_value=0.0,
        max_value=10.0,
        widget=forms.NumberInput(attrs={"class": "form-control", "step": "0.1"}),
    )
    weight_healthcare = forms.FloatField(
        label="Healthcare Weight",
        initial=1.0,
        min_value=0.0,
        max_value=10.0,
        widget=forms.NumberInput(attrs={"class": "form-control", "step": "0.1"}),
    )
    weight_civic = forms.FloatField(
        label="Civic Weight",
        initial=1.0,
        min_value=0.0,
        max_value=10.0,
        widget=forms.NumberInput(attrs={"class": "form-control", "step": "0.1"}),
    )
    thresholds_str = forms.CharField(
        label="Walking Thresholds (minutes)",
        initial="5, 10, 15",
        help_text="Comma-separated positive integers in ascending order (e.g. 5, 10, 15).",
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "5, 10, 15"}),
    )
    method_version = forms.CharField(
        label="Method Version",
        initial="v1.0",
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "v1.0"}),
    )

    class Meta:
        model = AnalysisProfile
        fields = [
            "name",
            "description",
            "method_version",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. Health & Transit Priority"}),
            "description": forms.Textarea(attrs={"class": "form-control", "rows": 3, "placeholder": "Description of analytical assumptions"}),
            "method_version": forms.TextInput(attrs={"class": "form-control", "placeholder": "v1.0"}),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Transparently support 'thresholds' alias for 'thresholds_str'
        if args and isinstance(args[0], dict) and "thresholds" in args[0] and "thresholds_str" not in args[0]:
            data = args[0].copy()
            data["thresholds_str"] = data["thresholds"]
            args = (data,) + args[1:]
        elif "data" in kwargs and kwargs["data"] and "thresholds" in kwargs["data"] and "thresholds_str" not in kwargs["data"]:
            data = kwargs["data"].copy()
            data["thresholds_str"] = data["thresholds"]
            kwargs["data"] = data

        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            weights = self.instance.category_weights or {}
            self.fields["weight_parks"].initial = weights.get("parks", 1.0)
            self.fields["weight_transit"].initial = weights.get("transit", 1.0)
            self.fields["weight_education"].initial = weights.get("education", 1.0)
            self.fields["weight_healthcare"].initial = weights.get("healthcare", 1.0)
            self.fields["weight_civic"].initial = weights.get("civic", 1.0)
            if self.instance.thresholds_minutes:
                self.fields["thresholds_str"].initial = ", ".join(
                    str(t) for t in self.instance.thresholds_minutes
                )

    def clean_thresholds_str(self) -> list[int]:
        raw = self.cleaned_data.get("thresholds_str", "")
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if not parts:
            raise ValidationError("At least one travel-time threshold must be provided.")
        thresholds: list[int] = []
        for part in parts:
            try:
                val = int(part)
            except ValueError:
                raise ValidationError(f"Invalid threshold '{part}'; thresholds must be integers.")
            if val <= 0:
                raise ValidationError("Thresholds must be positive numbers greater than 0.")
            thresholds.append(val)
        if thresholds != sorted(thresholds):
            raise ValidationError("Thresholds must be listed in strictly ascending order.")
        if len(set(thresholds)) != len(thresholds):
            raise ValidationError("Duplicate thresholds are not permitted.")
        return thresholds

    def clean_method_version(self) -> str:
        return self.cleaned_data.get("method_version") or "v1.0"

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        w_parks = cleaned_data.get("weight_parks", 0.0)
        w_transit = cleaned_data.get("weight_transit", 0.0)
        w_edu = cleaned_data.get("weight_education", 0.0)
        w_health = cleaned_data.get("weight_healthcare", 0.0)
        w_civic = cleaned_data.get("weight_civic", 0.0)

        total_weight = w_parks + w_transit + w_edu + w_health + w_civic
        if total_weight <= 0.0:
            raise ValidationError("At least one category must have a weight greater than zero.")

        cleaned_data["category_weights"] = {
            "parks": w_parks,
            "transit": w_transit,
            "education": w_edu,
            "healthcare": w_health,
            "civic": w_civic,
        }
        return cleaned_data

    def save(self, commit: bool = True) -> AnalysisProfile:
        instance: AnalysisProfile = super().save(commit=False)
        instance.category_weights = self.cleaned_data["category_weights"]
        instance.thresholds_minutes = self.cleaned_data["thresholds_str"]
        if commit:
            instance.save()
        return instance


class AnalysisRunLaunchForm(forms.Form):
    """Server-side validated form for initiating an analysis run."""

    study_area = forms.ModelChoiceField(
        queryset=StudyArea.objects.all(),
        empty_label=None,
        widget=forms.Select(attrs={"class": "form-control"}),
    )
    profile = forms.ModelChoiceField(
        queryset=AnalysisProfile.objects.all(),
        required=False,
        widget=forms.Select(attrs={"class": "form-control"}),
    )
    population_dataset = forms.ModelChoiceField(
        queryset=PopulationDataset.objects.all(),
        required=False,
        widget=forms.Select(attrs={"class": "form-control"}),
    )
    categories = forms.MultipleChoiceField(
        choices=[
            ("parks", "Parks & Recreation"),
            ("transit", "Public Transit"),
            ("education", "Education"),
            ("healthcare", "Healthcare"),
            ("civic", "Civic Services"),
        ],
        initial=["parks", "transit", "education", "healthcare", "civic"],
        widget=forms.CheckboxSelectMultiple,
    )
    thresholds = forms.CharField(
        initial="5, 10, 15",
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )

    def clean_thresholds(self) -> list[int]:
        raw = self.cleaned_data.get("thresholds", "")
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if not parts:
            raise ValidationError("Provide at least one threshold.")
        thresholds: list[int] = []
        for p in parts:
            try:
                v = int(p)
                if v <= 0:
                    raise ValueError
                thresholds.append(v)
            except ValueError:
                raise ValidationError(f"Invalid threshold '{p}'; must be a positive integer.")
        return sorted(list(set(thresholds)))
