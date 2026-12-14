nextflow.enable.dsl = 2

params.count_matrix = null
params.sample_sheet = null
params.output_dir = "./results"
params.method = "edger"
params.threads = 4
params.singularity_image = "bioconductor.sif"


include { EDGER_ANALYSIS } from "../modules/differential_expression/edger_analysis.nf"
include { DESEQ2_ANALYSIS } from "../modules/differential_expression/deseq2_analysis.nf"

workflow {
    log.info "pipeline=${workflow.scriptName} out=${params.output_dir}"

        counts = channel.fromPath(params.count_matrix)
        samples = params.sample_sheet ? channel.fromPath(params.sample_sheet) : null
        
        if (params.method == "edger") {
            EDGER_ANALYSIS(counts, samples)
            results_ch = EDGER_ANALYSIS.out.results
        } else if (params.method == "deseq2") {
            DESEQ2_ANALYSIS(counts, samples)
            results_ch = DESEQ2_ANALYSIS.out.results
        } else {
            log.error "Unknown method: ${params.method}"
            exit 1
        }
}
