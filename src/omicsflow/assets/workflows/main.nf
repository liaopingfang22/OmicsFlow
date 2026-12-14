nextflow.enable.dsl = 2

params.input = null
params.pipeline = "cnv"
params.output_dir = "./results"
params.threads = 4
params.singularity_cache = "/data/singularity"

workflow {
    // Nextflow 26 rejects statements at script level with
    // "Statements cannot be mixed with script declarations".

    log.info "OmicsFlow | pipeline=${params.pipeline} out=${params.output_dir}"
    log.info "OmicsFlow | pipeline file=${get_pipeline_file(params.pipeline)}"
}

def get_pipeline_file(pipeline_type) {
    // Nextflow 26 dropped Groovy `switch` statements inside `def` (compile
    // error "Unexpected input"). A map lookup is the supported equivalent and
    // keeps every alias in one place.
    def aliases = [
        "cnv": "cnv_workflow.nf",
        "de": "de_workflow.nf",
        "differential_expression": "de_workflow.nf",
        "qc": "qc_workflow.nf",
        "rnaseq": "rnaseq_workflow.nf",
        "rna_seq": "rnaseq_workflow.nf",
        "rna-seq": "rnaseq_workflow.nf",
        "wgs": "wgs_variant_workflow.nf",
        "variant_calling": "wgs_variant_workflow.nf",
        "variant-calling": "wgs_variant_workflow.nf",
        "metagenomics": "metagenomics_workflow.nf",
        "metagenome": "metagenomics_workflow.nf",
        "kraken": "metagenomics_workflow.nf",
        "amplicon": "amplicon_workflow.nf",
        "16s": "amplicon_workflow.nf",
        "its": "amplicon_workflow.nf",
        "dada2": "amplicon_workflow.nf",
        "tcr": "tcr_workflow.nf",
        "bcr": "tcr_workflow.nf",
        "immune": "tcr_workflow.nf",
        "repertoire": "tcr_workflow.nf",
        "atac": "atac_workflow.nf",
        "atacseq": "atac_workflow.nf",
        "atac-seq": "atac_workflow.nf",
        "chromatin": "atac_workflow.nf",
        "scrnaseq": "scrnaseq_workflow.nf",
        "scrna": "scrnaseq_workflow.nf",
        "single_cell": "scrnaseq_workflow.nf",
        "chipseq": "chipseq_workflow.nf",
        "chip-seq": "chipseq_workflow.nf",
        "chip": "chipseq_workflow.nf",
        "smrna": "smrna_workflow.nf",
        "small_rna": "smrna_workflow.nf",
        "mirna": "smrna_workflow.nf",
        "somatic": "somatic_workflow.nf",
        "methylation": "methylation_workflow.nf",
        "wgbs": "methylation_workflow.nf",
        "longread": "longread_workflow.nf",
        "nanopore": "longread_workflow.nf",
        "wes": "wes_workflow.nf",
        "exome": "wes_workflow.nf",
        "spatial": "spatial_workflow.nf",
        "proteomics": "proteomics_workflow.nf",
    ]

    def name = aliases.get(pipeline_type)
    if (name == null) {
        error "Unknown pipeline type: ${pipeline_type}"
    }
    return "${projectDir}/${name}"
}
