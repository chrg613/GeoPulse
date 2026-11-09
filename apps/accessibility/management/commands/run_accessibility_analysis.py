"""Management command to execute a population-weighted pedestrian accessibility analysis run."""

from django.core.management.base import BaseCommand, CommandError

from apps.accessibility.analysis.engine import AccessibilityAnalysisEngine
from apps.accessibility.models import AnalysisProfile, AnalysisRun, PopulationDataset
from apps.geography.models import StudyArea


class Command(BaseCommand):
    help = "Run population-weighted pedestrian accessibility analysis for a study area."

    def add_arguments(self, parser):
        parser.add_argument(
            "--study-area",
            type=str,
            default="noida-sector-62",
            help="StudyArea slug (default: noida-sector-62).",
        )
        parser.add_argument(
            "--dataset-id",
            type=int,
            default=None,
            help="Specific PopulationDataset ID to use.",
        )
        parser.add_argument(
            "--categories",
            type=str,
            default="parks,education,healthcare,transit,civic",
            help="Comma-separated category list.",
        )
        parser.add_argument(
            "--thresholds",
            type=str,
            default="5,10,15",
            help="Comma-separated travel-time thresholds in minutes (default: 5,10,15).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Simulate analysis without committing to database.",
        )

    def handle(self, *args, **options):
        slug = options["study_area"]
        study_area = StudyArea.objects.filter(slug=slug).first()
        if not study_area:
            raise CommandError(f"StudyArea with slug '{slug}' does not exist.")

        dataset_id = options.get("dataset_id")
        pop_dataset = None
        if dataset_id:
            pop_dataset = PopulationDataset.objects.filter(pk=dataset_id).first()
            if not pop_dataset:
                raise CommandError(f"PopulationDataset with ID {dataset_id} does not exist.")

        categories = [c.strip() for c in options["categories"].split(",") if c.strip()]
        thresholds = [int(t.strip()) for t in options["thresholds"].split(",") if t.strip()]

        self.stdout.write(self.style.MIGRATE_HEADING(f"Starting Accessibility Analysis for '{study_area.name}'..."))
        self.stdout.write(f"Categories: {categories}")
        self.stdout.write(f"Thresholds: {thresholds} minutes")

        engine = AccessibilityAnalysisEngine(
            study_area=study_area,
            population_dataset=pop_dataset,
            categories=categories,
            thresholds_minutes=thresholds,
        )

        run = engine.run(dry_run=options["dry_run"])

        self.stdout.write(self.style.SUCCESS(f"\nAnalysis Run Completed successfully!"))
        if not options["dry_run"]:
            self.stdout.write(f"Run ID:         {run.pk}")
        else:
            self.stdout.write(self.style.WARNING("Mode:           DRY RUN (Not persisted)"))

        metrics = run.summary_metrics
        self.stdout.write(f"Eligible Pop:   {metrics['eligible_population']:.1f}")
        self.stdout.write(f"Total Cells:    {metrics['total_cells_count']}")
        self.stdout.write(f"Populated Cells:{metrics['populated_cells_count']}")

        self.stdout.write("\nPopulation Coverage by Category:")
        for cat, data in metrics["categories"].items():
            if not data.get("is_calculable"):
                self.stdout.write(f"  • {cat:<12}: NOT CALCULABLE (No destinations in study area)")
                continue
            cov_strs = [
                f"<={t}m: {v['coverage_pct']:.1f}% ({v['covered_population']:.0f})"
                for t, v in data["cumulative_coverage"].items()
            ]
            self.stdout.write(f"  • {cat:<12}: {', '.join(cov_strs)}")

        comp = metrics.get("composite_scores", {})
        self.stdout.write("\nComposite Access Scores (Population-Weighted Mean):")
        for k, v in comp.items():
            if k.startswith("mean_score_") and v is not None:
                t = k.replace("mean_score_", "")
                self.stdout.write(f"  • {t} min: {v:.1f} / 100")

        max_t = thresholds[-1] if thresholds else 15
        gini = comp.get(f"gini_coefficient_{max_t}")
        if gini is not None:
            self.stdout.write(f"Equity ({max_t}m Gini): {gini:.4f}")
