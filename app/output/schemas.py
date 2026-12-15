 
from pydantic import BaseModel, Field
from typing import Optional, List, Literal


# Represents one transaction in a CAS report
class TransactionSchema(BaseModel):
    date: str
    type: str
    amount: Optional[str] = None
    units: Optional[str] = None
    nav: Optional[str] = None

# Represents the CAS investment details of a scheme
class CASDetailsSchema(BaseModel):
    closing_units: Optional[str] = None
    closing_nav: Optional[str] = None
    valuation: Optional[str] = None
    as_of: Optional[str] = None
    transactions: List[TransactionSchema] = Field(default_factory=list)

# Represents an arbitrage fund
class ArbitrageSchema(BaseModel):
    matched_fund: Optional[str] = None
    nav: Optional[str] = None
    nav_date: Optional[str] = None
    source: Optional[str] = "sample_csv"

# Represents the result of matching a CAS scheme
class MatchSchema(BaseModel):
    method: Literal["ISIN", "CODE", "FUZZY_NAME", "NONE"]
    confidence: float
    assumption: bool = True

# Represents one field-level comparison
class ComparisonFieldSchema(BaseModel):
    field: str
    cas: Optional[str] = None
    arbitrage: Optional[str] = None
    equal: bool

# Represents the comparison results for one scheme
class ComparisonSchema(BaseModel):
    fields: List[ComparisonFieldSchema] = Field(default_factory=list)

# Represents a change detected between two reports
class ChangeSchema(BaseModel):
    type: str
    detail: str
# Represents opportunity analysis results
class OpportunityAnalysisSchema(BaseModel):
    enabled: bool = False
    reason: Optional[str] = None
# Represents an error encountered during processing
class ErrorSchema(BaseModel):
    stage: str
    message: str
    code: Optional[str] = None
# Represents the complete result for one CAS scheme
class SchemeSchema(BaseModel):
    amc_name: str
    scheme_name: str
    scheme_code: Optional[str] = None
    isin: Optional[str] = None
    cas: CASDetailsSchema
    arbitrage: ArbitrageSchema
    match: MatchSchema
    comparison: ComparisonSchema
    changes: List[ChangeSchema] = Field(default_factory=list)
    opportunity_analysis: OpportunityAnalysisSchema
    status: Literal["MATCHED", "PARTIAL", "UNMATCHED", "ERROR"]
    errors: List[ErrorSchema] = Field(default_factory=list)

# Represents the complete CAS microservice response
class CASResponseSchema(BaseModel):
    schema_version: str = "1.0"
    processing_id: str
    report_id: str
    processing_date: str
    investor_ref: str
    status: Literal["COMPLETED", "PARTIAL", "FAILED"]
    schemes: List[SchemeSchema] = Field(default_factory=list)
    errors: List[ErrorSchema] = Field(default_factory=list)
