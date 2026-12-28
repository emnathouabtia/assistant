---
resource_type: storage
source: https://learn.microsoft.com/azure/templates/microsoft.storage/storageaccounts
---
# Storage account

## Account, name and redundancy
A storage account is `Microsoft.Storage/storageAccounts` with `kind: 'StorageV2'`. Its name is unique across all of Azure, 3 to 24 characters, lowercase letters and digits only, no hyphens. The SKU is the redundancy: `Standard_LRS` keeps three copies in one datacenter and is the cheapest.

## Blob versioning and soft delete
Data protection is configured on the blob service, a child resource that is always named `default`. `isVersioningEnabled` keeps the previous versions of a blob when it is overwritten. `deleteRetentionPolicy` keeps deleted blobs (recycle bin, undelete) for 1 to 365 days, and `containerDeleteRetentionPolicy` does the same for containers. Old versions are billed as storage.

```bicep
resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: sa
  name: 'default'
  properties: {
    isVersioningEnabled: true
    deleteRetentionPolicy: {
      enabled: true
      days: 7
    }
    containerDeleteRetentionPolicy: {
      enabled: true
      days: 7
    }
  }
}
```

## Blob containers
A container is a folder-like group of blobs. It is a child of the blob service, so the template needs both resources. Container names use lowercase letters, digits and hyphens, 3 to 63 characters. Keep `publicAccess: 'None'` so that nobody can read files anonymously.

```bicep
resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: sa
  name: 'default'
}

resource uploads 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobs
  name: 'uploads'
  properties: {
    publicAccess: 'None'
  }
}
```

## Lifecycle rules: delete or archive old files automatically
A management policy, always named `default`, moves blobs to a cooler tier or deletes them after a number of days without modification. It lowers the cost of logs and backups.

```bicep
resource lifecycle 'Microsoft.Storage/storageAccounts/managementPolicies@2023-05-01' = {
  parent: sa
  name: 'default'
  properties: {
    policy: {
      rules: [
        {
          name: 'delete-old-blobs'
          enabled: true
          type: 'Lifecycle'
          definition: {
            filters: {
              blobTypes: [
                'blockBlob'
              ]
            }
            actions: {
              baseBlob: {
                tierToCool: {
                  daysAfterModificationGreaterThan: 30
                }
                delete: {
                  daysAfterModificationGreaterThan: 90
                }
              }
            }
          }
        }
      ]
    }
  }
}
```

## Security of a storage account
Set `supportsHttpsTrafficOnly: true`, `minimumTlsVersion: 'TLS1_2'` and `allowBlobPublicAccess: false` in the account properties. Never output an account key: outputs are stored in the deployment history in clear text.
