---
resource_type: keyvault
source: https://learn.microsoft.com/azure/templates/microsoft.keyvault/vaults
---
# Key Vault

## Vault, name and tier
A key vault is `Microsoft.KeyVault/vaults`. It stores secrets, keys and certificates. The name is unique across Azure, 3 to 24 characters, letters, digits and hyphens, and starts with a letter. `tenantId` is required. The `standard` tier protects keys in software; `premium` uses hardware modules.

## Access with RBAC
`enableRbacAuthorization: true` means that permissions come from Azure role assignments instead of the older access policies. The identity that creates the vault cannot automatically read its secrets: it needs a role such as Key Vault Secrets User.

## Soft delete, retention and purge protection
Soft delete keeps a deleted vault recoverable for 7 to 90 days (`softDeleteRetentionInDays`); the value cannot be changed after creation. `enablePurgeProtection: true` forbids permanent deletion before the end of that period. It can never be turned off again, so enable it only when the user asks for it.

## Network rules
`networkAcls` restricts who can reach the vault. `defaultAction: 'Deny'` blocks everyone except the listed IP addresses, and `bypass: 'AzureServices'` still lets trusted Azure services in.

## Secrets in a template
Do not create secrets in the template: their value would have to be written in the source or passed in clear text. Create the vault only, then add the secrets with the Azure CLI or the portal.
