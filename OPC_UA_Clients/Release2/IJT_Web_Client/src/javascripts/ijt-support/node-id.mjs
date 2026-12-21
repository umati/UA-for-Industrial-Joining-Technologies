export function nodeIdSeparator (identifier, nodeIdType) {
  const hasNodeIdType = nodeIdType !== null && nodeIdType !== undefined && nodeIdType !== ''
  const numericType = hasNodeIdType ? Number(nodeIdType) : Number.NaN
  const separators = [';i=', ';i=', ';i=', ';s=', ';g=', ';b=']
  if (separators[numericType]) return separators[numericType]
  const numericIdentifier =
    identifier !== null &&
    identifier !== undefined &&
    identifier !== '' &&
    Number.isFinite(Number(identifier))
  return numericIdentifier ? ';i=' : ';s='
}

export function stringifyNodeId (nodeId) {
  if (typeof nodeId === 'string' || nodeId instanceof String) {
    return nodeId
  }
  return `ns=${nodeId.NamespaceIndex}${nodeIdSeparator(nodeId.Identifier, nodeId.NodeIdType)}${nodeId.Identifier}`
}
