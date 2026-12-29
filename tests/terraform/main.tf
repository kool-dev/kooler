terraform {
  backend "s3" {
    bucket                      = "client-test"
    key                         = "state/terraform.tfstate"
    region                      = "us-east-1"
    use_path_style              = true
    use_lockfile                = true
    skip_credentials_validation = true
    skip_metadata_api_check     = true
    skip_requesting_account_id  = true
    skip_region_validation      = true
  }
}

output "round_trip" {
  value = "saved"
}
