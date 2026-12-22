package cmd

import (
	"context"

	"github.com/GlueOps/tools-api/cli/api"
	"github.com/GlueOps/tools-api/cli/internal/spec"
	"github.com/spf13/cobra"
)

var awsCmd = &cobra.Command{
	Use:   "aws",
	Short: "AWS account operations",
}

var awsSetupCredentialsCmd = &cobra.Command{
	Use:   "setup-credentials",
	Short: spec.Summary("/v1/setup-aws-account-credentials", "post", "Set up access to an AWS sub-account"),
	Long:  spec.Description("/v1/setup-aws-account-credentials", "post", ""),
	RunE: func(cmd *cobra.Command, args []string) error {
		accountName, _ := cmd.Flags().GetString("account-name")
		client, err := newClient()
		if err != nil {
			return err
		}
		resp, err := client.CreateCredentialsForAwsCaptainAccountV1SetupAwsAccountCredentialsPost(
			context.Background(),
			api.CreateCredentialsForAwsCaptainAccountV1SetupAwsAccountCredentialsPostJSONRequestBody{
				AwsSubAccountName: accountName,
			},
		)
		if err != nil {
			return err
		}
		return handleResponse(resp)
	},
}

var awsCustomerEnvCmd = &cobra.Command{
	Use:   "customer-env",
	Short: spec.Summary("/v1/customer-aws-env", "post", "Create the .env file for a customer's AWS account"),
	Long:  spec.Description("/v1/customer-aws-env", "post", ""),
	RunE: func(cmd *cobra.Command, args []string) error {
		flag := func(name string) string {
			value, _ := cmd.Flags().GetString(name)
			return value
		}
		client, err := newClient()
		if err != nil {
			return err
		}
		region := flag("region")
		resp, err := client.CreateCustomerAwsEnvV1CustomerAwsEnvPost(
			context.Background(),
			api.CreateCustomerAwsEnvV1CustomerAwsEnvPostJSONRequestBody{
				Name:         flag("name"),
				RoleArn:      flag("role-arn"),
				ExternalId:   flag("external-id"),
				HubAccountId: flag("hub-account-id"),
				SsoStartUrl:  flag("sso-start-url"),
				SsoRegion:    flag("sso-region"),
				Region:       &region,
			},
		)
		if err != nil {
			return err
		}
		return handleResponse(resp)
	},
}

var awsNukeAccountCmd = &cobra.Command{
	Use:   "nuke-account",
	Short: spec.Summary("/v1/nuke-aws-captain-account", "delete", "Nuke an AWS sub-account"),
	Long:  spec.Description("/v1/nuke-aws-captain-account", "delete", ""),
	RunE: func(cmd *cobra.Command, args []string) error {
		accountName, _ := cmd.Flags().GetString("account-name")
		client, err := newClient()
		if err != nil {
			return err
		}
		resp, err := client.NukeAwsCaptainAccountV1NukeAwsCaptainAccountDelete(
			context.Background(),
			api.NukeAwsCaptainAccountV1NukeAwsCaptainAccountDeleteJSONRequestBody{
				AwsSubAccountName: accountName,
			},
		)
		if err != nil {
			return err
		}
		return handleResponse(resp)
	},
}

func init() {
	awsSetupCredentialsCmd.Flags().String("account-name", "", spec.FlagDesc("AWS sub-account name", "AwsCredentialsRequest", "aws_sub_account_name"))
	awsSetupCredentialsCmd.MarkFlagRequired("account-name")

	awsNukeAccountCmd.Flags().String("account-name", "", spec.FlagDesc("AWS sub-account name to nuke", "AwsNukeAccountRequest", "aws_sub_account_name"))
	awsNukeAccountCmd.MarkFlagRequired("account-name")

	awsCustomerEnvCmd.Flags().String("name", "", spec.FlagDesc("Short name for the customer account", "CustomerAwsEnvRequest", "name"))
	awsCustomerEnvCmd.MarkFlagRequired("name")
	awsCustomerEnvCmd.Flags().String("role-arn", "", spec.FlagDesc("Role ARN printed by setup-role.sh", "CustomerAwsEnvRequest", "role_arn"))
	awsCustomerEnvCmd.MarkFlagRequired("role-arn")
	awsCustomerEnvCmd.Flags().String("external-id", "", spec.FlagDesc("External ID printed by setup-role.sh", "CustomerAwsEnvRequest", "external_id"))
	awsCustomerEnvCmd.MarkFlagRequired("external-id")
	awsCustomerEnvCmd.Flags().String("hub-account-id", "", spec.FlagDesc("Hub account that the role trusts", "CustomerAwsEnvRequest", "hub_account_id"))
	awsCustomerEnvCmd.MarkFlagRequired("hub-account-id")
	awsCustomerEnvCmd.Flags().String("sso-start-url", "", spec.FlagDesc("AWS access portal URL", "CustomerAwsEnvRequest", "sso_start_url"))
	awsCustomerEnvCmd.MarkFlagRequired("sso-start-url")
	awsCustomerEnvCmd.Flags().String("sso-region", "", spec.FlagDesc("Region of IAM Identity Center", "CustomerAwsEnvRequest", "sso_region"))
	awsCustomerEnvCmd.MarkFlagRequired("sso-region")
	awsCustomerEnvCmd.Flags().String("region", "us-west-2", spec.FlagDesc("Region of the cluster", "CustomerAwsEnvRequest", "region"))

	awsCmd.AddCommand(awsSetupCredentialsCmd)
	awsCmd.AddCommand(awsCustomerEnvCmd)
	awsCmd.AddCommand(awsNukeAccountCmd)
	rootCmd.AddCommand(awsCmd)
}
