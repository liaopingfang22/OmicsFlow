nextflow.enable.dsl = 2

params.sample_sheet = null
params.reference = null
params.bt2_index = null
params.gtf = null
params.peak_type = "narrow"
params.output_dir = "./results"
params.threads = 8
params.singularity_cache = "/data/singularity"

include { QC_FASTQC; QC_MULTIQC } from "../modules/quality_control/qc.nf"
include { BOWTIE2_INDEX; BOWTIE2_ALIGN; MACS3_CALLPEAK; ANNOTATE_PEAKS; FIND_MOTIFS } from "../modules/chipseq/chipseq_analysis.nf"
include { SAMTOOLS_INDEX_TUPLE } from "../modules/utils/samtools.nf"

workflow {
    log.info "pipeline=${workflow.scriptName} out=${params.output_dir}"

    Channel.fromPath(params.sample_sheet).splitCsv(header: true, sep: '\t')
        .map { row -> tuple(row.sample_id, file(row.reads)) }
        .set { samples_ch }

    QC_FASTQC(samples_ch.map { s, r -> tuple(s, [r]) })
    QC_MULTIQC(QC_FASTQC.out.zip.collect())

    BOWTIE2_ALIGN(samples_ch, file(params.bt2_index), file(params.reference))
    SAMTOOLS_INDEX_TUPLE(BOWTIE2_ALIGN.out.bam)
    MACS3_CALLPEAK(BOWTIE2_ALIGN.out.bam, params.peak_type)
    ANNOTATE_PEAKS(MACS3_CALLPEAK.out.peaks.map { s, p -> p }.collect(), file(params.gtf))
    FIND_MOTIFS(MACS3_CALLPEAK.out.summits.map { s, p -> p }.collect(), file(params.reference))
}

