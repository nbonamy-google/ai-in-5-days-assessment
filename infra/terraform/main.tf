terraform {
  required_version = ">= 1.6.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  required_apis = [
    "run.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudscheduler.googleapis.com",
    "secretmanager.googleapis.com",
    "cloudtrace.googleapis.com",
    "monitoring.googleapis.com",
    "logging.googleapis.com",
    "aiplatform.googleapis.com",
  ]
}

resource "google_project_service" "apis" {
  for_each           = toset(local.required_apis)
  service            = each.value
  disable_on_destroy = false
}

# -----------------------------------------------------------------------------
# Artifact Registry for container images
# -----------------------------------------------------------------------------
resource "google_artifact_registry_repository" "focuspulse" {
  location      = var.region
  repository_id = var.artifact_repo_id
  description   = "Container registry for FocusPulse 3-Agent ADK service"
  format        = "DOCKER"

  depends_on = [google_project_service.apis]
}

# -----------------------------------------------------------------------------
# Least-privilege Service Accounts & IAM
# -----------------------------------------------------------------------------
resource "google_service_account" "runtime" {
  account_id   = "${var.service_name}-runtime"
  display_name = "FocusPulse Cloud Run Runtime SA"
}

resource "google_project_iam_member" "runtime_roles" {
  for_each = toset([
    "roles/aiplatform.user",
    "roles/cloudtrace.agent",
    "roles/monitoring.metricWriter",
    "roles/logging.logWriter",
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_service_account" "scheduler" {
  account_id   = "${var.service_name}-sched"
  display_name = "FocusPulse Cloud Scheduler Invoker SA"
}

# -----------------------------------------------------------------------------
# Secret Manager placeholder for optional Gemini API Key
# -----------------------------------------------------------------------------
resource "google_secret_manager_secret" "gemini_api_key" {
  count     = var.use_vertex_ai ? 0 : 1
  secret_id = "${var.service_name}-gemini-api-key"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "runtime_secret_access" {
  count     = var.use_vertex_ai ? 0 : 1
  secret_id = google_secret_manager_secret.gemini_api_key[0].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime.email}"
}

# -----------------------------------------------------------------------------
# Cloud Run v2 Service (FastAPI Dashboard + ADK 2.x 3-Agent Runtime)
# -----------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "focuspulse" {
  name     = var.service_name
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    service_account = google_service_account.runtime.email

    scaling {
      min_instance_count = var.min_instances
      max_instance_count = var.max_instances
    }

    containers {
      image = var.container_image

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
        cpu_idle = true
      }

      env {
        name  = "GOOGLE_GENAI_USE_VERTEXAI"
        value = var.use_vertex_ai ? "TRUE" : "FALSE"
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = var.region
      }
      env {
        name  = "FOCUS_OFFLINE_FALLBACK"
        value = "true"
      }
      env {
        name  = "OTEL_SERVICE_NAME"
        value = var.service_name
      }
      env {
        name  = "OTEL_EXPORTER"
        value = "gcp"
      }

      dynamic "env" {
        for_each = var.use_vertex_ai ? [] : [1]
        content {
          name = "GEMINI_API_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.gemini_api_key[0].secret_id
              version = "latest"
            }
          }
        }
      }

      startup_probe {
        http_get {
          path = "/health"
          port = 8080
        }
        initial_delay_seconds = 5
        period_seconds        = 10
        failure_threshold     = 5
      }

      liveness_probe {
        http_get {
          path = "/health"
          port = 8080
        }
        period_seconds    = 30
        failure_threshold = 3
      }
    }
  }

  depends_on = [google_project_service.apis]
}

resource "google_cloud_run_v2_service_iam_member" "scheduler_invoker" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.focuspulse.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.scheduler.email}"
}

# -----------------------------------------------------------------------------
# Cloud Scheduler: 15-minute incremental delta triage trigger (OIDC authenticated)
# -----------------------------------------------------------------------------
resource "google_cloud_scheduler_job" "delta_triage" {
  name        = "${var.service_name}-delta-triage"
  description = "Triggers FocusPulse ADK 2.x Scanning -> Rating delta triage every 15 minutes"
  schedule    = var.triage_cron_schedule
  time_zone   = var.timezone
  region      = var.region

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.focuspulse.uri}/api/refresh"
    headers = {
      "Content-Type" = "application/json"
    }
    body = base64encode("{}")

    oidc_token {
      service_account_email = google_service_account.scheduler.email
      audience              = google_cloud_run_v2_service.focuspulse.uri
    }
  }

  depends_on = [google_cloud_run_v2_service_iam_member.scheduler_invoker]
}
