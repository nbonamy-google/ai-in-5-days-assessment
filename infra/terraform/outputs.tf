output "cloud_run_url" {
  description = "Deployed FocusPulse Cloud Run service URL"
  value       = google_cloud_run_v2_service.focuspulse.uri
}

output "runtime_service_account" {
  description = "Least-privilege runtime service account email"
  value       = google_service_account.runtime.email
}

output "scheduler_job_name" {
  description = "Cloud Scheduler delta triage job name"
  value       = google_cloud_scheduler_job.delta_triage.name
}

output "artifact_registry_repository" {
  description = "Artifact Registry repository path"
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.focuspulse.repository_id}"
}
