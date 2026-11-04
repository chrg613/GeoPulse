from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection


class Command(BaseCommand):
    help = "Print database and PostGIS geospatial library versions."

    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            raise CommandError("GeoPulse requires PostgreSQL with PostGIS.")

        query = """
            SELECT
                version(),
                PostGIS_Full_Version(),
                PostGIS_GEOS_Version(),
                PostGIS_PROJ_Version(),
                PostGIS_GDAL_Version()
        """
        try:
            with connection.cursor() as cursor:
                cursor.execute(query)
                postgres, postgis, geos, proj, gdal = cursor.fetchone()
        except DatabaseError as exc:
            raise CommandError(
                "Could not query PostGIS. Check that the extension is installed and the database is reachable."
            ) from exc

        self.stdout.write(self.style.SUCCESS("GeoPulse spatial stack is reachable."))
        self.stdout.write(f"PostgreSQL: {postgres.splitlines()[0]}")
        self.stdout.write(f"PostGIS: {postgis}")
        self.stdout.write(f"GEOS: {geos}")
        self.stdout.write(f"PROJ: {proj}")
        self.stdout.write(f"GDAL: {gdal}")
