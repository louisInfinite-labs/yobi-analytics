# The separate, read-only function behind the public GET /creators/{creatorId}/videos/on-this-day route. It was created by hand on 2026-12-03 and is
# live; this file describes it. It is not expected to be in Terraform state: every resource here must be imported before any apply
# (docs/f37-production-deployment-safety.md, "Terraform").
# The role is created by hand like the other roles (this project's CLI user has no IAM write access); its policy is terraform/manual-iam/policy-api-public-read.json
# and its trust policy terraform/manual-iam/trust-api-public-read.json. Code is deployed with `aws lambda update-function-code` like every other function.
locals {
  api_public_read_role_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/yobi-analytics-api-public-read-role"
}

resource "aws_lambda_function" "api_public_read" {
  function_name = "yobi-analytics-api-public-read"
  role          = local.api_public_read_role_arn
  handler       = "api.api_handler.lambda_handler"
  runtime       = "python3.12"
  timeout       = 25
  memory_size   = 1024
  filename      = local.lambda_placeholder_zip

  # Its own concurrency: a burst on this public route cannot use up the 50 executions the rest of the API shares (the 20 come out of the account's unreserved pool), and the rest of the API cannot starve it.
  reserved_concurrent_executions = 20

  # No environment variable at all: the route needs no secret, no secret locator, no bucket override (the read path resolves the fixed history bucket itself) and no
  # storage setting (it reads S3 and the topic catalog directly). The writer switch is therefore absent: off.

  lifecycle {
    ignore_changes = [filename, source_code_hash]
  }
}

resource "aws_apigatewayv2_integration" "api_public_read" {
  api_id                 = aws_apigatewayv2_api.http_api.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.api_public_read.arn
  payload_format_version = "2.0"
}

# Deliberately not in local.api_routes: this route points at this function, and no other route does.
resource "aws_apigatewayv2_route" "on_this_day" {
  api_id    = aws_apigatewayv2_api.http_api.id
  route_key = "GET /creators/{creatorId}/videos/on-this-day"
  target    = "integrations/${aws_apigatewayv2_integration.api_public_read.id}"
}

# Only this one route may invoke the function (not every route of the API, as the shared function's permission allows).
resource "aws_lambda_permission" "apigw_invoke_api_public_read" {
  statement_id  = "apigateway-invoke-on-this-day"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.api_public_read.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.http_api.execution_arn}/*/GET/creators/*/videos/on-this-day"
}
