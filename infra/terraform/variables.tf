variable "project_id" {
  description = "Target Google Cloud Project ID"
  type        = string
}

variable "region" {
  description = "Google Cloud region for Cloud Run, Artifact Registry, and Cloud Scheduler"
  type        = string
  default     = "us-central1"
}

variable "service_name" {
  description = "Cloud Run service name"
  type        = string
  default     = "focuspulse-adk"
}

variable "artifact_repo_id" {
  description = "Artifact Registry Docker repository ID"
  type        = string
  default     = "focuspulse-repo"
}

variable "container_image" {
  description = "Fully-qualified Artifact Registry container image URI"
  type        = string
}

variable "use_vertex_ai" {
  description = "Use Vertex AI ADC instead of a Secret Manager GEMINI_API_KEY"
  type        = bool
  default     = true
}

variable "min_instances" {
  description = "Minimum Cloud Run instances"
  type        = number
  default     = 0
}

variable "max_instances" {
  description = "Maximum Cloud Run instances"
  type        = number
  default     = 3
}

variable "triage_cron_schedule" {
  description = "Cron schedule for periodic delta triage refresh"
  type        = string
  default     = "*/15 * * * *"
}

variable "timezone" {
  description = "IANA timezone for Cloud Scheduler"
  type        = string
  default     = "America/Chicago"
}
