// Mirrors `TransactionSerializer` in
// `property_rental/rentals/api/serializers.py`. Field names MUST match the
// serializer exactly (snake_case preserved on purpose).
export type Transaction = {
  loan?: number | null
  id: number
  property: number
  tenant: number | null
  date: string
  category: string
  settlement_override?: 'deposit_applied' | 'financed' | null
  settlement_kind?: 'cash' | 'allocation' | 'financed' | 'deposit_applied' | 'other_noncash' | 'unknown'
  tax_kind?: 'income_tax' | 'property_charge' | 'unknown' | null
  period: string
  currency: string
  amount: string  // Decimal as string
  type: string    // read-only
  comment: string | null
  deposit_movement: number | null  // read-only link to a deposit movement
}
