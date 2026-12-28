---
resource_type: general
source: https://learn.microsoft.com/azure/azure-resource-manager/bicep/file
---
# Writing Bicep

## Child resources and parent
A child resource, such as a database inside a server, uses the `parent` property with the symbolic name of the parent, and only its own short name in `name`. Bicep then creates the parent first; an explicit `dependsOn` is not needed.

## Symbolic names and references
Refer to another resource of the file by its symbolic name, for example `plan.id` or `site.properties.defaultHostName`. The reference creates the dependency automatically.

## Common compilation errors
BCP037 means that a property is not allowed on this type: it is misspelled, or it is at the wrong level. BCP036 means that a value has the wrong type or is not one of the accepted values. BCP035 means that a required property is missing. BCP057 means that a name does not exist in the file. BCP081 means that the resource type or its API version is unknown: use the version of the reference template.

## Syntax
Properties are written one per line without commas. Strings use single quotes. String interpolation is written `'${name}-suffix'`. Decorators such as `@secure()` go on the line above the parameter.

## Outputs
Outputs return values after the deployment, such as a host name. They are saved in clear text in the deployment history, so they must never contain a password, a key or a connection string.
