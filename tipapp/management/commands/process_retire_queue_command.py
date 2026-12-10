"""
Management command to process jobs queued for retirement.

Picks up jobs in RETIRE_QUEUED status one at a time and performs the full
retire sequence:
  1. Move the processed data folder to the retired archive
     (and move an unprocessed upload from pending_imports to the
     uploads history folder, if any)
  2. Delete GeoServer Coverage Stores (mosaic + individual images)
  3. Delete TIF files from GeoServer storage (rclone mount)
  4. Delete PostGIS records (footprints, boundaries, centroids)
  5. Mark the job as RETIRED

If any unrecoverable error occurs the job is marked RETIRE_FAILED so the
operator can investigate and retry.

Registered as a django-cron job (ProcessRetireQueueCronJob) running every
minute. Can also be invoked manually via:
  python manage.py process_retire_queue_command
"""

import logging
import os
import shutil

import requests as http_requests
from django.core.management import base
from django.utils import timezone
from django_cron import CronJobBase, Schedule
from sqlalchemy import create_engine, text

from thermalimageprocessing.file_utils import copy_tree_files_only
from tipapp import settings

logger = logging.getLogger(__name__)


def _process_retire_queue(stdout=None):
    """Query all RETIRE_QUEUED jobs and retire them one by one."""
    from tipapp.models import ThermalProcessingJob

    queued_jobs = ThermalProcessingJob.objects.filter(status='RETIRE_QUEUED').order_by('updated_at')

    count = queued_jobs.count()
    if count == 0:
        msg = "No jobs queued for retirement."
        if stdout:
            stdout.write(msg)
        logger.info("process_retire_queue: no jobs queued.")
        return

    msg = f"Found {count} job(s) queued for retirement."
    if stdout:
        stdout.write(msg)
    logger.info(f"process_retire_queue: found {count} queued job(s).")

    for job in queued_jobs:
        _retire_job(job, stdout)


def _move_pending_archive_to_uploads_history(job, now):
    """Move the job's uploaded archive from pending_imports to the uploads history folder.

    Processed jobs keep their original archive there too, so the Original File
    download on the Upload & Monitor page works for the retired job.

    Returns an error message on failure, otherwise None.
    """
    file_path = job.file_path
    if not file_path:
        return None

    pending_dir = os.path.realpath(settings.PENDING_IMPORT_PATH)
    real_path = os.path.realpath(file_path)
    if os.path.dirname(real_path) != pending_dir or not os.path.isfile(real_path):
        return None

    dest = os.path.join(settings.UPLOADS_HISTORY_PATH, os.path.basename(real_path))
    if os.path.exists(dest):
        dest = f"{dest}.RETIRED_{now.strftime('%Y%m%d_%H%M%S')}"

    try:
        os.makedirs(settings.UPLOADS_HISTORY_PATH, exist_ok=True)
        try:
            os.rename(real_path, dest)
        except OSError:
            # Cross-filesystem move: copy the file data only (no metadata),
            # same as the upload handling in unzip_and_prepare.
            shutil.copyfile(real_path, dest)
            os.unlink(real_path)
        logger.info(f"Pending archive moved to uploads history: {real_path} -> {dest}")
        return None
    except Exception as e:
        error_msg = f"Failed to move pending archive to uploads history: {e}"
        logger.error(error_msg, exc_info=True)
        return error_msg


def _retire_job(job, stdout=None):
    """Perform the full retire sequence for a single job."""
    flight_name = job.flight_name
    # flight_timestamp is used for GeoServer store names and PostGIS flight_datetime column
    flight_timestamp = flight_name.replace("FireFlight_", "")
    now = timezone.now()

    if stdout:
        stdout.write(f"Retiring job {job.id} ({flight_name})...")
    logger.info(f"process_retire_queue: starting retirement of job {job.id} ({flight_name}).")

    # Mark as RETIRING so the UI reflects active progress
    job.status = 'RETIRING'
    job.current_step = 'Retiring: moving data folder'
    job.save(update_fields=['status', 'current_step', 'updated_at'])

    errors = []

    # ------------------------------------------------------------------
    # Step 1: Move the processed data folder to the retired archive
    # ------------------------------------------------------------------
    original_folder = os.path.join(settings.DATA_STORAGE, flight_name)
    retired_dest = os.path.join(settings.RETIRED_STORAGE, flight_name)

    # If the destination already exists (re-retirement of the same flight),
    # append a timestamp to avoid shutil.move placing the folder inside it.
    if os.path.exists(retired_dest):
        retired_dest = f"{retired_dest}.RETIRED_{now.strftime('%Y%m%d_%H%M%S')}"
        logger.warning(
            f"Retired destination already exists; using timestamped path: {retired_dest}"
        )

    if os.path.exists(original_folder):
        try:
            try:
                os.rename(original_folder, retired_dest)
            except OSError:
                # Cross-filesystem move: copy contents then remove source.
                # copy_tree_files_only avoids calling shutil.copystat on directories,
                # which fails with EPERM on restricted storage mounts (e.g. Azure
                # Container rclone mounts) that do not permit setting directory metadata.
                copy_tree_files_only(original_folder, retired_dest)
                shutil.rmtree(original_folder)
            logger.info(f"Retired folder moved: {original_folder} -> {retired_dest}")
        except Exception as e:
            error_msg = f"Failed to move folder to retired archive: {e}"
            logger.error(error_msg, exc_info=True)
            errors.append(error_msg)
    else:
        logger.warning(
            f"Processed data folder not found (may have been moved already): {original_folder}"
        )

    # ------------------------------------------------------------------
    # Step 1b: Move an unprocessed upload out of pending_imports
    # ------------------------------------------------------------------
    # A job retired before processing (e.g. QUEUED) still has its archive in
    # pending_imports. If it stays there, the next import run finds the job by
    # file_path and processes the retired flight again.
    pending_error = _move_pending_archive_to_uploads_history(job, now)
    if pending_error:
        errors.append(pending_error)

    # ------------------------------------------------------------------
    # Step 2: Delete GeoServer Coverage Stores
    # ------------------------------------------------------------------
    job.current_step = 'Retiring: removing GeoServer stores'
    job.save(update_fields=['current_step', 'updated_at'])

    gs_url_base = settings.GEOSERVER_REST_BASE_URL

    if settings.GEOSERVER_USERNAME and settings.GEOSERVER_PASSWORD:
        try:
            # List all coverage stores to find individual image stores for this flight
            list_response = http_requests.get(
                gs_url_base,
                headers={'Accept': 'application/json'},
                auth=(settings.GEOSERVER_USERNAME, settings.GEOSERVER_PASSWORD),
                timeout=30,
            )
            stores_to_delete = []

            if list_response.status_code == 200:
                store_list = list_response.json().get('coverageStores', {}).get('coverageStore', [])
                img_prefix = f"{flight_timestamp}_img_"
                for store in store_list:
                    name = store.get('name', '')
                    if name == f"{flight_name}.tif" or name.startswith(img_prefix):
                        stores_to_delete.append(name)
                logger.info(f"GeoServer stores to delete for {flight_name}: {stores_to_delete}")
            else:
                logger.warning(
                    f"Could not list GeoServer stores (status {list_response.status_code}). "
                    "Will attempt mosaic store deletion directly."
                )
                stores_to_delete = [f"{flight_name}.tif"]

            for store_name in stores_to_delete:
                # GeoServer REST API treats the last dot-separated segment as a format
                # specifier, so a store named "foo.tif" accessed as ".../foo.tif" is
                # parsed as store="foo", format="tif" -> 404.
                # Appending ".json" makes GeoServer parse it as store="foo.tif", format="json".
                delete_url = f"{gs_url_base}{store_name}.json?recurse=true"
                del_response = http_requests.delete(
                    delete_url,
                    auth=(settings.GEOSERVER_USERNAME, settings.GEOSERVER_PASSWORD),
                    timeout=30,
                )
                if del_response.status_code in [200, 404]:
                    logger.info(
                        f"GeoServer store deleted (or not found): {store_name} "
                        f"(status {del_response.status_code})"
                    )
                elif del_response.status_code == 405:
                    # 405 Method Not Allowed: the store does not exist under this name
                    # or a proxy is blocking the DELETE method. Either way there is
                    # nothing to clean up — log a warning and continue.
                    logger.warning(
                        f"GeoServer DELETE returned 405 for store '{store_name}'. "
                        "The store may not exist or DELETE is blocked by a proxy. Skipping."
                    )
                else:
                    error_msg = (
                        f"Failed to delete GeoServer store '{store_name}': "
                        f"status {del_response.status_code}"
                    )
                    logger.error(error_msg)
                    errors.append(error_msg)
        except Exception as e:
            error_msg = f"GeoServer deletion error: {e}"
            logger.error(error_msg, exc_info=True)
            errors.append(error_msg)
    else:
        logger.warning("GeoServer credentials not set; skipping GeoServer deletion.")

    # ------------------------------------------------------------------
    # Step 3: Delete TIF files from GeoServer storage (rclone mount)
    # ------------------------------------------------------------------
    job.current_step = 'Retiring: removing GeoServer storage files'
    job.save(update_fields=['current_step', 'updated_at'])

    gs_storage_base = settings.GEOSERVER_STORAGE_PATH
    mosaic_tif = os.path.join(gs_storage_base, f"{flight_name}.tif")
    images_dir = os.path.join(gs_storage_base, f"{flight_name}_images")

    for path, label in [(mosaic_tif, "mosaic TIF"), (images_dir, "images directory")]:
        if os.path.exists(path):
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
                logger.info(f"Deleted GeoServer storage {label}: {path}")
            except Exception as e:
                error_msg = f"Failed to delete GeoServer storage {label} '{path}': {e}"
                logger.error(error_msg, exc_info=True)
                errors.append(error_msg)
        else:
            logger.warning(
                f"GeoServer storage {label} not found (may have been removed already): {path}"
            )

    # ------------------------------------------------------------------
    # Step 4: Delete PostGIS records
    # ------------------------------------------------------------------
    job.current_step = 'Retiring: removing PostGIS records'
    job.save(update_fields=['current_step', 'updated_at'])

    raw_postgis_url = settings.POSTGIS_DATABASE_URL
    if raw_postgis_url:
        postgis_url = raw_postgis_url.replace('postgis://', 'postgresql://')
        try:
            engine = create_engine(postgis_url)
            with engine.connect() as conn:
                for table in ['hotspot_flight_footprints', 'hotspot_boundaries', 'hotspot_centroids']:
                    try:
                        result = conn.execute(
                            text(f"DELETE FROM {table} WHERE flight_datetime = :ts"),
                            {"ts": flight_timestamp},
                        )
                        conn.commit()
                        logger.info(
                            f"Deleted {result.rowcount} rows from {table} "
                            f"for flight_datetime={flight_timestamp}"
                        )
                    except Exception as table_err:
                        conn.rollback()
                        # A missing table means there is no data to remove — log a
                        # warning and continue rather than aborting the whole step.
                        logger.warning(
                            f"Could not delete from PostGIS table '{table}' "
                            f"(table may not exist): {table_err}"
                        )
        except Exception as e:
            error_msg = f"PostGIS deletion error: {e}"
            logger.error(error_msg, exc_info=True)
            errors.append(error_msg)
    else:
        logger.warning("POSTGIS_DATABASE_URL not set; skipping PostGIS deletion.")

    # ------------------------------------------------------------------
    # Step 5: Finalise the job record
    # ------------------------------------------------------------------
    if errors:
        job.status = 'RETIRE_FAILED'
        job.error_message = '\n'.join(errors)
        job.current_step = 'Retire failed — check error message for details'
        job.save(update_fields=['status', 'error_message', 'current_step', 'updated_at'])
        logger.error(
            f"process_retire_queue: job {job.id} ({flight_name}) RETIRE_FAILED. "
            f"Errors: {errors}"
        )
        if stdout:
            stdout.write(f"  -> Job {job.id} ({flight_name}) RETIRE_FAILED.")
    else:
        # Rename flight_name to free up the unique slot for future re-uploads.
        # Format: FireFlight_20231214_093139.RETIRED_20260313_143022
        retired_flight_name = f"{flight_name}.RETIRED_{now.strftime('%Y%m%d_%H%M%S')}"
        job.flight_name = retired_flight_name
        job.status = 'RETIRED'
        job.retired_at = now
        job.current_step = 'Retired'
        job.save(update_fields=['flight_name', 'status', 'retired_at', 'current_step', 'updated_at'])
        logger.info(f"process_retire_queue: job {job.id} ({flight_name}) RETIRED successfully. flight_name renamed to '{retired_flight_name}'.")
        if stdout:
            stdout.write(f"  -> Job {job.id} ({flight_name}) RETIRED.")


class Command(base.BaseCommand):
    help = "Process jobs that are queued for retirement (RETIRE_QUEUED status)."

    def handle(self, *args, **kwargs):
        _process_retire_queue(self.stdout)


class ProcessRetireQueueCronJob(CronJobBase):
    """django-cron job: process RETIRE_QUEUED jobs every minute."""
    RUN_EVERY_MINS = 1
    schedule = Schedule(run_every_mins=RUN_EVERY_MINS)
    code = 'tipapp.ProcessRetireQueueCronJob'

    def do(self):
        _process_retire_queue()
