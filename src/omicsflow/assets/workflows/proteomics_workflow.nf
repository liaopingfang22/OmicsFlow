nextflow.enable.dsl = 2

params.sample_sheet = null
params.fasta = null
params.mq_params = null
params.method = "dda"
params.output_dir = "./results"
params.threads = 8
params.singularity_cache = "/data/singularity"

include { MAXQUANT_SEARCH; DIANN_ANALYSIS } from "../modules/proteomics/proteomics_analysis.nf"

workflow {
    log.info "pipeline=${workflow.scriptName} out=${params.output_dir}"

    if (params.method == "dda") {
        Channel.fromPath("${params.sample_sheet}").splitCsv(header: true, sep: '\t')
            .map { row -> file(row.mzml) }
            .collect()
            .set { mzml_ch }
        MAXQUANT_SEARCH(mzml_ch, file(params.fasta), file(params.mq_params))
    } else {
        Channel.fromPath("${params.sample_sheet}").splitCsv(header: true, sep: '\t')
            .map { row -> file(row.mzml) }
            .collect()
            .set { mzml_ch }
        DIANN_ANALYSIS(mzml_ch, file(params.fasta))
    }
}

